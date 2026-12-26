import pytest

from ragnaros import daemon as ragnarosd


class FakeDev:
    def initialize(self):
        pass

    def reset_display(self):
        pass

    def close(self):
        pass


def test_wait_for_device_retries_until_present(monkeypatch):
    calls = {"n": 0, "pids": []}

    def flaky(pids):
        calls["n"] += 1
        calls["pids"].append(pids)
        if calls["n"] < 3:
            raise RuntimeError("cannot open Ragnaros USB device; check udev permissions")
        return FakeDev()

    monkeypatch.setattr(ragnarosd.protocol, "Ragnaros", flaky)
    monkeypatch.setattr(ragnarosd.time, "sleep", lambda s: None)
    deck = ragnarosd.Deck()
    assert calls["n"] == 3
    assert calls["pids"] == [(0x3001,)] * 3  # only the SS552 unless asked
    assert isinstance(deck.dev, FakeDev)
    assert deck.experimental_id is None
    deck.dev.close()

def test_wait_for_device_exits_without_libusb(monkeypatch):
    def broken(pids):
        raise RuntimeError("libusb-1.0 is required to activate Ragnaros input")

    monkeypatch.setattr(ragnarosd.protocol, "Ragnaros", broken)
    try:
        ragnarosd.Deck()
    except SystemExit as error:
        assert "libusb" in str(error)
    else:
        raise AssertionError("expected SystemExit when libusb is missing")


def test_an_untested_device_is_marked_experimental(monkeypatch, capsys):
    class UntestedDev(FakeDev):
        pid = 0x2000
        experimental = True

    monkeypatch.setattr(ragnarosd.protocol, "Ragnaros", lambda pids: UntestedDev())
    deck = ragnarosd.Deck((0x3001, 0x2000))
    assert deck.experimental_id == "0200:2000"
    assert "EXPERIMENTAL: opened untested device 0200:2000" in capsys.readouterr().err


@pytest.fixture
def decks_built(monkeypatch):
    """main() up to the point it builds the Deck: which product IDs it got."""
    built = []

    class StubDeck:
        def __init__(self, pids):
            built.append(pids)

        def run(self):
            pass

    monkeypatch.setattr(ragnarosd, "Deck", StubDeck)
    monkeypatch.delenv(ragnarosd.protocol.EXPERIMENTAL_ENV, raising=False)
    return built


def test_main_opens_only_the_ss552_by_default(decks_built, capsys):
    assert ragnarosd.main([]) == 0
    assert decks_built == [(0x3001,)]
    assert "EXPERIMENTAL" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--experimental-pid", "0x2000"],
                                  ["--experimental-pid=2000"]])
def test_main_takes_an_experimental_pid(decks_built, capsys, argv):
    assert ragnarosd.main(argv) == 0
    assert decks_built == [(0x3001, 0x2000)]
    assert "EXPERIMENTAL: also accepting 0200:2000" in capsys.readouterr().err


def test_main_reads_the_experimental_pid_from_the_environment(decks_built, monkeypatch):
    monkeypatch.setenv(ragnarosd.protocol.EXPERIMENTAL_ENV, "0x2000")
    assert ragnarosd.main([]) == 0
    assert decks_built == [(0x3001, 0x2000)]


@pytest.mark.parametrize("argv", [["--experimental-pid", "nope"], ["--experimental-pid"]])
def test_main_refuses_a_bad_experimental_pid(decks_built, capsys, argv):
    assert ragnarosd.main(argv) == 2
    assert decks_built == []
    assert "ragnarosd:" in capsys.readouterr().err


def test_help_documents_the_experimental_pid(capsys):
    assert ragnarosd.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "--experimental-pid" in out and "RAGNAROS_EXPERIMENTAL_PID" in out


def test_reconnect_uses_wait_loop(monkeypatch):
    monkeypatch.setattr(ragnarosd.protocol, "Ragnaros", lambda pids: FakeDev())
    monkeypatch.setattr(ragnarosd.time, "sleep", lambda s: None)

    class BareDeck(ragnarosd.Deck):
        def apply_profile(self):
            pass

    deck = BareDeck.__new__(BareDeck)
    deck.dev = FakeDev()
    deck.reconnect()
    assert isinstance(deck.dev, FakeDev)
    assert deck.mic_muted is None
    assert deck.obs_state is None


def test_poll_player_converts_microseconds_to_seconds():
    """playerctl reports position and mpris:length in microseconds."""
    deck = ragnarosd.Deck.__new__(ragnarosd.Deck)
    deck.profile = {}
    deck._run = lambda cmd, timeout=1.0: (
        0, "spotify\tPlaying\tSong\tArtist\t27862750\t50150000\t")
    player = deck.poll_player()
    assert player["position"] == pytest.approx(27.86275)
    assert player["length"] == pytest.approx(50.15)


def test_poll_player_skips_non_playing_entries():
    deck = ragnarosd.Deck.__new__(ragnarosd.Deck)
    deck.profile = {}
    deck._run = lambda cmd, timeout=1.0: (0, "\n".join([
        "firefox\tPaused\tTab\t\t0\t\t",
        "spotify\tPlaying\tSong\tArtist\t1000000\t2000000\t",
    ]))
    player = deck.poll_player()
    assert player["title"] == "Song"
    assert player["position"] == pytest.approx(1.0)


def test_push_strip_frame_keeps_segment_order():
    """Slot 0 is the leftmost panel; each crop is rotated on its own."""
    import io

    from PIL import Image

    quarters = [(220, 20, 20), (20, 200, 20), (20, 20, 220), (220, 200, 20)]
    frame = Image.new("RGB", (704, 124))
    for i, color in enumerate(quarters):
        frame.paste(Image.new("RGB", (176, 124), color), (i * 176, 0))

    sent = {}

    class RecordingDev:
        def send_image(self, seg, data, strip=False):
            sent[seg] = data

        def flush(self):
            pass

    deck = ragnarosd.Deck.__new__(ragnarosd.Deck)
    deck.dev = RecordingDev()
    deck.push_strip_frame(frame)

    assert sorted(sent) == [0, 1, 2, 3]
    for seg, color in enumerate(quarters):
        panel = Image.open(io.BytesIO(sent[seg])).rotate(180)  # as the panel shows it
        assert panel.size == (176, 124)
        for channel, expected in zip(panel.getpixel((88, 62)), color):
            assert abs(channel - expected) < 12


def bare_deck(profile=None, **state):
    """A Deck with no hardware: enough state for the pure logic paths."""
    deck = ragnarosd.Deck.__new__(ragnarosd.Deck)
    deck.profile = profile if profile is not None else {"_name": "test"}
    deck.layer = deck.layer_hold = deck.pinned = deck.player = None
    deck.dash_cards = None
    deck.alert = None
    deck.alert_next = 0.0
    deck.control = None
    deck.locked = False
    deck.idle_face = None
    deck.idle_playing = False
    deck.dash_next = deck.np_next = deck.gif_next = deck.overlay_until = 0.0
    deck.brightness = 100
    deck.pomo = deck.obs_state = None
    deck._last_toast = ("", 0.0)
    deck._last_error = None
    deck.painted, deck.badges, deck.strip_held = {}, {}, False
    deck.log_usage = lambda *a, **k: None
    deck.paint_keys = lambda: None
    deck.__dict__.update(state)
    return deck


@pytest.mark.parametrize("locked,brightness,device_brightness", [
    (False, 35, 35),
    (True, 35, 0),
])
def test_reset_display_resets_firmware_then_repaints(locked, brightness, device_brightness):
    calls = []

    class RecordingDev:
        def reset_display(self):
            calls.append("firmware reset")

        def set_brightness(self, value):
            calls.append(("brightness", value))

    deck = bare_deck(locked=locked, brightness=brightness, dev=RecordingDev())
    deck.apply_profile = lambda: calls.append("repaint")

    assert deck.handle_control(["reset-display"]) == {
        "ok": True, "profile": "test", "brightness": 35, "locked": locked}
    assert calls == ["firmware reset", ("brightness", device_brightness), "repaint"]


PROFILE = {
    "_name": "test",
    "keys": {"0": {"action": "base-zero"}, "1": {"action": "base-one"}},
    "knobs": {"0": {"press": "base-knob"}},
    "layers": {"media": {"keys": {"0": {"action": "layer-zero"}},
                         "knobs": {"0": {"press": "layer-knob"}}}},
}


def test_layer_keys_lay_over_the_base_profile():
    deck = bare_deck(PROFILE)
    assert deck.active_keys()["0"]["action"] == "base-zero"
    deck.set_layer("media")
    assert deck.active_keys()["0"]["action"] == "layer-zero"
    assert deck.active_keys()["1"]["action"] == "base-one"  # falls through
    assert deck.active_knobs()["0"]["press"] == "layer-knob"


def test_unknown_layer_is_refused():
    deck = bare_deck(PROFILE)
    assert deck.set_layer("nope") is False
    assert deck.layer is None
    assert deck.set_layer("base") is True


def test_layer_action_toggles():
    deck = bare_deck(PROFILE)
    deck.run_deck_action("layer:media")
    assert deck.layer == "media"
    deck.run_deck_action("layer:media")
    assert deck.layer is None


def test_a_dashboard_view_key_opens_and_closes_itself():
    deck = bare_deck(PROFILE)
    deck.run_deck_action("dashboard:cpu,ram,temp")
    assert deck.pinned == "dashboard" and deck.dash_cards == ["cpu", "ram", "temp"]
    deck.run_deck_action("dashboard:net")  # a different view stays pinned
    assert deck.pinned == "dashboard" and deck.dash_cards == ["net"]
    deck.run_deck_action("dashboard:net")  # the same view again puts it away
    assert deck.pinned is None


def test_a_profile_can_own_the_strip():
    deck = bare_deck(dict(PROFILE, strip={"pinned": "dashboard"}))
    deck.paint_keys = lambda: None
    deck.strip_tick = lambda now: None
    deck.apply_profile()
    assert deck.pinned == "dashboard"


def test_tapping_the_last_panel_toggles_the_dashboard():
    deck = bare_deck(PROFILE)
    deck.strip_touch(3, ("strip_touch", 3, True))
    assert deck.pinned == "dashboard"
    deck.strip_touch(0, ("strip_touch", 0, True))  # any tap puts it away again
    assert deck.pinned is None


def test_taps_control_the_player_when_one_is_playing(monkeypatch):
    ran = []
    monkeypatch.setattr(ragnarosd, "run_action", ran.append)
    deck = bare_deck(PROFILE, player={"title": "x"})
    for idx in (0, 1, 2):
        deck.strip_touch(idx, ("strip_touch", idx, True))
    assert ran == ["playerctl play-pause", "playerctl previous", "playerctl next"]


def test_configured_touch_wins_over_the_defaults(monkeypatch):
    ran = []
    monkeypatch.setattr(ragnarosd, "run_action", ran.append)
    profile = dict(PROFILE, strip={"touch": {"3": "custom-action"}})
    deck = bare_deck(profile)
    deck.strip_touch(3, ("strip_touch", 3, True))
    assert ran == ["custom-action"] and deck.pinned is None


def test_swipe_cycles_profiles(monkeypatch):
    monkeypatch.setattr(ragnarosd, "available_profiles", lambda: ["a", "b", "c"])
    switched = []
    deck = bare_deck(dict(PROFILE, _name="b"))
    deck.switch_profile = switched.append  # append returns None, like a switch that went fine
    deck.strip_swipe(1, ("strip_swipe", 1, None))
    deck.strip_swipe(-1, ("strip_swipe", -1, None))
    assert switched == ["c", "a"]


def test_idle_faces_are_validated():
    assert bare_deck({"_name": "t"}).idle_faces() == list(ragnarosd.DEFAULT_IDLE_FACES)
    assert bare_deck({"strip": {"idle": "dashboard"}}).idle_faces() == ["dashboard"]
    assert bare_deck({"strip": {"idle": ["nonsense"]}}).idle_faces() == \
        list(ragnarosd.DEFAULT_IDLE_FACES)


def test_the_shell_notification_echo_is_dropped():
    shown = []
    deck = bare_deck(PROFILE)
    deck.show_toast = lambda *a, **k: shown.append(a)
    payload = {"app": "Signal", "summary": "hola", "body": "que tal"}
    deck.on_notification(payload)
    deck.on_notification(payload)  # the bus carries every Notify twice
    assert len(shown) == 1


def test_our_own_notifications_never_bounce_back():
    shown = []
    deck = bare_deck(dict(PROFILE, notifications={"ignore": ["muted"]}))
    deck.show_toast = lambda *a, **k: shown.append(a)
    deck.on_notification({"app": "Ragnaros", "summary": "Pomodoro", "body": ""})
    deck.on_notification({"app": "muted", "summary": "x", "body": ""})
    assert shown == []


def test_control_status_and_errors(monkeypatch):
    monkeypatch.setattr(ragnarosd, "available_profiles", lambda: ["test"])
    deck = bare_deck(PROFILE)
    status = deck.handle_control(["status"])
    assert status["ok"] and status["layer"] == "base" and status["strip"] == "keys"
    assert "experimental" not in status
    deck.experimental_id = "0200:2000"
    assert deck.handle_control(["status"])["experimental"].startswith("0200:2000 (untested")
    deck.experimental_id = None
    assert deck.handle_control([])["ok"] is False
    assert deck.handle_control(["nonsense"])["ok"] is False
    assert deck.handle_control(["profile", "ghost"])["ok"] is False
    assert deck.handle_control(["layer", "media"]) == {"ok": True, "layer": "media"}
    reply = deck.handle_control(["dashboard", "on"])
    assert reply["ok"] and reply["dashboard"] is True
    assert deck.handle_control(["dashboard", "cpu,ram"])["cards"] == ["cpu", "ram"]


def test_idle_rotation_period_is_per_profile():
    assert bare_deck({"_name": "t"}).idle_face_seconds() == ragnarosd.IDLE_FACE_SECONDS
    assert bare_deck({"strip": {"idle_seconds": 90}}).idle_face_seconds() == 90.0
    assert bare_deck({"strip": {"idle_seconds": "nope"}}).idle_face_seconds() == \
        ragnarosd.IDLE_FACE_SECONDS
    assert bare_deck({"strip": {"idle_seconds": 0}}).idle_face_seconds() == 3.0


def test_an_alert_owns_the_strip_until_a_press_clears_it(monkeypatch):
    ran = []
    monkeypatch.setattr(ragnarosd, "run_action", ran.append)
    deck = bare_deck(PROFILE)
    deck.set_alert("claude", "Claude terminó", "VT-Ragnaros")
    assert deck.strip_state() == "alert"
    deck.handle_event(("key", 0, True))
    assert deck.alert is None
    assert ran == []  # the press that dismisses does nothing else
    deck.handle_event(("key", 0, True))
    assert ran == ["base-zero"]  # the next one works normally


def test_a_grabbing_watcher_suppresses_profile_actions(monkeypatch):
    ran = []
    monkeypatch.setattr(ragnarosd, "run_action", ran.append)

    class Grabber:
        def __init__(self):
            self.subscribers = [object()]
            self.sent = []

        def broadcast(self, event):
            self.sent.append(event)

        def grabbed(self):
            return True

    deck = bare_deck(PROFILE, control=Grabber())
    deck.handle_event(("key", 0, True))
    assert ran == []                              # the script owns the deck
    assert deck.control.sent[0]["type"] == "key"  # but still sees the press


def test_control_alert_and_watch_commands():
    deck = bare_deck(PROFILE)
    assert deck.handle_control(["alert", "Claude terminó", "VT-Ragnaros"])["ok"]
    assert deck.alert["summary"] == "Claude terminó"
    reply = deck.handle_control(["watch", "--grab"])
    assert reply["_stream"] == {"grab": True}
    assert deck.handle_control(["alert", "--clear"])["cleared"] is True
    assert deck.alert is None


def started(monkeypatch, action):
    """The argv run_action hands to Popen for one action."""
    calls = []
    monkeypatch.setattr(ragnarosd.subprocess, "Popen",
                        lambda argv, **kw: calls.append(argv))
    ragnarosd.run_action(action)
    return calls


def test_actions_expand_home_without_a_shell(monkeypatch):
    monkeypatch.setenv("HOME", "/home/deck")
    assert started(monkeypatch, "ghostty --working-directory=~/proyectos/trabajo") == [
        ["ghostty", "--working-directory=/home/deck/proyectos/trabajo"]]
    assert started(monkeypatch, "xdg-open ~/Documentos") == [
        ["xdg-open", "/home/deck/Documentos"]]
    assert started(monkeypatch, "notify-send 'a~b' key=~/x") == [
        ["notify-send", "a~b", "key=~/x"]]  # only --option=~, not any =~


def test_actions_are_not_run_through_a_shell(monkeypatch):
    assert started(monkeypatch, "echo $HOME | wc -c") == [
        ["echo", "$HOME", "|", "wc", "-c"]]
    assert started(monkeypatch, "sh -c 'echo $HOME | wc -c'") == [
        ["sh", "-c", "echo $HOME | wc -c"]]


def test_the_work_profile_paths_reach_ghostty_expanded(monkeypatch):
    monkeypatch.setenv("HOME", "/home/deck")
    keys = ragnarosd.load_profile("work")["keys"]
    for key in ("0", "1"):
        (argv,) = started(monkeypatch, keys[key]["action"])
        assert argv[1].startswith("--working-directory=/home/deck/proyectos/")


class PaintDev(FakeDev):
    def __init__(self):
        self.images, self.flushed = [], 0

    def send_image(self, key, data, strip=False):
        self.images.append((key, strip, len(data)))

    def flush(self):
        self.flushed += 1


def painting_deck(tmp_path, profile=None):
    from PIL import Image

    deck = bare_deck(profile or {"_name": "test", "keys": {"0": {"icon": "icons/lock.png", "action": "true"}},
                                 "layers": {"media": {}}})
    del deck.paint_keys  # the real one this time
    deck.dev = PaintDev()
    deck.key_anims, deck._icon_cache, deck._loop_cache = {}, {}, {}
    deck.mic_muted = deck.mic_key = deck.pomo_key = None
    deck.obs_keys = {}
    deck.last_activity = 0.0
    tile, frame = tmp_path / "tile.png", tmp_path / "frame.png"
    Image.new("RGB", (112, 112), (242, 163, 58)).save(tile)
    Image.new("RGB", (704, 124), (20, 20, 20)).save(frame)
    return deck, str(tile), str(frame)


def test_a_painted_key_wins_until_the_profile_repaints(tmp_path):
    deck, tile, _ = painting_deck(tmp_path)
    deck.key_anims[4] = [[(b"x", 0.1)], 0, 0.0]
    reply = deck.handle_control(["paint", "key", "4", tile, "key", "9", tile])
    assert reply["ok"] and reply["painted"] == ["key:4", "key:9"]
    assert [i[0] for i in deck.dev.images] == [4, 9]
    assert 4 not in deck.key_anims            # its GIF stops under the tile
    before = len(deck.dev.images)
    from PIL import Image
    deck.repaint_tile(4, Image.new("RGB", (112, 112)))
    assert len(deck.dev.images) == before     # a state tile does not paint over it
    assert deck.handle_control(["status"])["painted"] == [4, 9]


def test_the_profile_takes_the_deck_back_and_says_so(tmp_path):
    class Listener:
        subscribers, sent = [], []

        def broadcast(self, event):
            self.sent.append(event)

        def grabbed(self):
            return False

    deck, tile, frame = painting_deck(tmp_path)
    deck.control = Listener()
    deck.handle_control(["paint", "key", "0", tile, "key", "7", tile, "strip", frame])
    assert deck.strip_held and deck.strip_state() == "painted"
    deck.dev.images.clear()
    assert deck.set_layer("media")            # any repaint: a layer, a profile, an unlock
    assert deck.painted == {} and not deck.strip_held
    assert [i[0] for i in deck.dev.images] == [0, 7]   # 0 gets its icon back, 7 goes dark
    assert {"type": "paint", "state": "cleared"}.items() <= deck.control.sent[0].items()


def test_a_held_strip_is_left_alone_and_a_timed_one_expires(tmp_path, monkeypatch):
    deck, _, frame = painting_deck(tmp_path)
    deck.handle_control(["paint", "strip", frame])
    assert [i[1] for i in deck.dev.images] == [True] * 4       # four panels
    idle = []
    monkeypatch.setattr(deck, "idle_tick", idle.append)
    import time
    deck.strip_tick(time.monotonic() + 9999)
    assert idle == []                                           # held: nobody else draws
    assert deck.handle_control(["paint", "strip", "--release"])["painted"] == ["strip:released"]
    deck.strip_tick(time.monotonic() + 1)
    assert len(idle) == 1
    deck.handle_control(["paint", "strip", frame, "--seconds=5"])
    assert not deck.strip_held and deck.overlay_until > 0


def test_a_badge_goes_on_the_keys_own_icon_and_survives_a_repaint(tmp_path):
    deck, tile, _ = painting_deck(tmp_path)
    assert deck.handle_control(["paint", "badge", "0", "3", "#3fbf7f"])["ok"]
    assert deck.badges == {0: ("3", (63, 191, 127))}
    plain = len(deck._icon_jpeg(deck.asset("icons/lock.png")))
    assert deck.dev.images[-1][0] == 0 and deck.dev.images[-1][2] != plain
    deck.paint_keys()
    assert deck.dev.images[-1][2] != plain    # still badged after the profile repaints
    deck.handle_control(["paint", "badge", "0"])
    assert deck.badges == {} and deck.dev.images[-1][2] == plain
    deck.handle_control(["paint", "badge", "5", "1"])   # no icon there: kept, nothing drawn
    assert deck.badges == {5: ("1", (242, 163, 58))}


def test_paint_refuses_nonsense_without_touching_the_deck(tmp_path):
    deck, tile, _ = painting_deck(tmp_path)
    for bad in (["paint"], ["paint", "key", "12", tile], ["paint", "key", "1"],
                ["paint", "key", "1", "/no/such/file.png"], ["paint", "sticker", "1"]):
        assert deck.handle_control(bad)["ok"] is False
    assert deck.dev.images == []


def test_swiping_skips_a_client_screen_while_no_client_is_connected(monkeypatch):
    switched = []
    monkeypatch.setattr(ragnarosd, "available_profiles", lambda: ["agents", "streaming", "work"])
    monkeypatch.setattr(ragnarosd, "is_external", lambda name: name == "agents")
    deck = bare_deck({"_name": "work"})
    deck.switch_profile = switched.append
    deck.cycle_profile(1)
    assert switched == ["streaming"]              # wraps past "agents"

    class Listening:
        subscribers = [object()]

    deck.control = Listening()
    deck.cycle_profile(1)
    assert switched[-1] == "agents"


CLIENT_SCREEN_PRESSES = [
    ("knob", lambda deck: deck.handle_event(("knob_press", 3, True))),
    ("key", lambda deck: deck.handle_event(("key", 9, True))),
    ("ragnarosctl key", lambda deck: deck.handle_control(["key", "9"])),
]


@pytest.mark.parametrize("press", [p for _, p in CLIENT_SCREEN_PRESSES],
                         ids=[name for name, _ in CLIENT_SCREEN_PRESSES])
def test_a_press_opens_a_client_screen_only_while_a_client_is_connected(monkeypatch, press):
    switched, shown = [], []
    monkeypatch.setattr(ragnarosd, "is_external", lambda name: name == "agents")
    deck = bare_deck({"_name": "work", "keys": {"9": {"profile": "agents"}},
                      "knobs": {"3": {"press": "profile:agents"}}})
    deck.switch_profile = switched.append
    deck.show_toast = lambda *a, **k: shown.append(a)
    press(deck)
    assert switched == []                         # still on "work", which has keys...
    assert "agents" in shown[0][1]                # ...and the strip says why

    class Listening:
        subscribers = [object()]

        def broadcast(self, event):
            pass

        def grabbed(self):
            return False

    deck.control = Listening()
    press(deck)
    assert switched == ["agents"] and len(shown) == 1


def test_knob_4_never_leaves_a_bundled_profile_for_a_blank_screen():
    for name in ("streaming", "work", "ai-tools", "system"):
        deck = bare_deck(ragnarosd.load_profile(name))
        deck.show_toast = lambda *a, **k: None
        deck.handle_event(("knob_press", 3, True))
        assert deck.profile["_name"] == name


# -- profiles with mistakes ---------------------------------------------------

GOOD = 'keys:\n  "0":\n    action: "true"\n'
BROKEN = 'keys:\n  "0":\n   action: "true\n'


@pytest.fixture
def own_profiles(tmp_path, monkeypatch):
    """A user's own profiles folder and state; write(name, text) saves a file there."""
    folder = tmp_path / "profiles"
    folder.mkdir()
    monkeypatch.setattr(ragnarosd.paths, "available_profiles",
                        lambda: sorted(p.stem for p in folder.glob("*.yaml")))
    monkeypatch.setattr(ragnarosd.paths, "profile_path", lambda name: str(folder / f"{name}.yaml"))
    monkeypatch.setattr(ragnarosd, "STATE_DIR", str(tmp_path / "state"))
    clock = iter(range(1_000_000_000, 2_000_000_000, 10))

    def write(name, text):
        path = folder / f"{name}.yaml"
        path.write_text(text)
        ragnarosd.os.utime(path, (stamp := next(clock), stamp))

    return write


def loaded_deck(name="good"):
    deck = bare_deck(ragnarosd.load_profile(name), notices=[], drawn=[])
    deck.notify = deck.notices.append
    deck.paint_keys = lambda: deck.drawn.append(deck.profile["_name"])
    deck.strip_tick = lambda now: None
    deck._profile_mtime = deck._mtime()
    return deck


@pytest.mark.parametrize("text,why", [
    (BROKEN, "line 3"), ("", "not a profile"), ("- a\n- b\n", "not a profile"), (None, "No such file")])
def test_a_profile_that_does_not_load_says_which_and_why(own_profiles, text, why):
    if text is not None:
        own_profiles("mine", text)
    with pytest.raises(ragnarosd.ProfileError, match=why) as error:
        ragnarosd.load_profile("mine")
    assert str(error.value).startswith("mine.yaml: ")
    assert ragnarosd.is_external("mine") is False


def test_one_bad_entry_costs_that_entry(own_profiles):
    own_profiles("mine", """
keys:
  3: {action: unquoted}
  "4":
  five: {action: nope}
  "12": {action: nope}
  "0": just-text
knobs:
  0: {press: "true"}
  "1":
layers:
  media: {keys: {x: {action: nope}, "1": {action: ok}}}
  empty:
strip: gifs
""")
    profile = ragnarosd.load_profile("mine")
    assert profile["keys"] == {"3": {"action": "unquoted"}}
    assert profile["knobs"] == {"0": {"press": "true"}}
    assert profile["layers"] == {"media": {"keys": {"1": {"action": "ok"}}}, "empty": {}}
    issues = "\n".join(ragnarosd.validate_profile(profile))
    for where in ("keys.4", "keys.five", "keys.12", "keys.0", "knobs.1", "layers.media.keys.x", "strip"):
        assert f"mine: {where}:" in issues


def test_switching_to_a_broken_profile_keeps_the_current_one(own_profiles):
    own_profiles("good", GOOD)
    own_profiles("bad", BROKEN)
    ragnarosd.save_profile_name("good")
    deck = loaded_deck()
    reply = deck.handle_control(["profile", "bad"])
    assert reply["ok"] is False and "bad.yaml" in reply["error"] and reply["profile"] == "good"
    assert deck.profile["_name"] == "good" and deck.drawn[-1] == "good"
    assert ragnarosd.saved_profile_name() == "good"
    assert len(deck.notices) == 1 and "bad.yaml" in deck.notices[0]
    assert deck.handle_control(["profile", "good"]) == {"ok": True, "profile": "good"}


def test_a_profile_that_fails_while_it_is_painted_is_not_kept(own_profiles):
    own_profiles("good", GOOD)
    own_profiles("odd", GOOD)
    deck = loaded_deck()

    def paint():
        if deck.profile["_name"] == "odd":
            raise OSError("cannot identify image file 'x.png'")
        deck.drawn.append(deck.profile["_name"])

    deck.paint_keys = paint
    assert "x.png" in deck.switch_profile("odd")
    assert deck.profile["_name"] == "good" and deck.drawn[-1] == "good"

    def gone():
        raise RuntimeError("USB write failed")

    deck.paint_keys = gone  # not the profile's fault: the main loop has to reconnect
    with pytest.raises(RuntimeError):
        deck.switch_profile("odd")


def test_cycling_goes_past_a_broken_profile(own_profiles):
    for name, text in (("a", GOOD), ("b", BROKEN), ("c", GOOD)):
        own_profiles(name, text)
    deck = loaded_deck("a")
    deck.cycle_profile(1)
    assert deck.profile["_name"] == "c"
    deck.cycle_profile(-1)
    assert deck.profile["_name"] == "a"


def test_a_bad_save_is_tried_once_and_the_next_good_one_loads(own_profiles):
    own_profiles("good", GOOD)
    deck = loaded_deck()
    own_profiles("good", BROKEN)
    for _ in range(5):
        deck.maybe_reload_profile()
    assert len(deck.notices) == 1
    assert deck.profile["keys"] == {"0": {"action": "true"}}
    own_profiles("good", GOOD.replace("true", "false"))
    deck.maybe_reload_profile()
    assert deck.profile["keys"] == {"0": {"action": "false"}}


def test_starting_with_a_broken_profile_uses_the_bundled_one(own_profiles, monkeypatch, capsys):
    monkeypatch.setattr(ragnarosd.protocol, "Ragnaros", lambda pids: FakeDev())
    own_profiles("streaming", BROKEN)  # the user's own copy of the default is broken too
    own_profiles("mine", BROKEN)
    ragnarosd.save_profile_name("mine")
    deck = ragnarosd.Deck()
    assert deck.profile["_name"] == "streaming" and len(deck.profile["keys"]) > 1
    assert "mine.yaml" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["echo 'never closed", "  ", 5, {"a": 1}])
def test_an_action_that_cannot_run_is_only_logged(monkeypatch, action):
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(ragnarosd.subprocess, "Popen", missing)
    ragnarosd.run_action(action)


def test_an_error_in_the_loop_is_logged_once_and_the_deck_goes_on(monkeypatch, capsys):
    class Stop(BaseException):
        pass

    class BadEvents(FakeDev):
        polls = 0

        def keep_alive(self):
            pass

        def poll(self, timeout):
            self.polls += 1
            if self.polls == 5:
                raise Stop
            return ("key", 0, 1)

    monkeypatch.setattr(ragnarosd.control, "Control", lambda: (_ for _ in ()).throw(OSError("no socket")))
    monkeypatch.setattr(ragnarosd.dbuswatch, "DBusWatch", lambda: None)
    deck = bare_deck(dev=BadEvents(), keepalive_next=0.0)
    deck.apply_profile = lambda: None

    def boom(event):
        raise KeyError("rotate")

    deck.handle_event = boom
    with pytest.raises(Stop):
        deck.run()
    assert deck.dev.polls == 5
    assert capsys.readouterr().err.count("KeyError: 'rotate'") == 1
