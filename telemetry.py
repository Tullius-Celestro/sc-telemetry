import ctypes
import json
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

import grpc
import requests
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import MessageToDict

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass  # python-dotenv not installed; rely on environment variables only


BASE_DIR = Path(__file__).resolve().parent
GEN_DIR = BASE_DIR / "generated"
if str(GEN_DIR) not in sys.path:
    sys.path.insert(0, str(GEN_DIR))

from sc.game.telemetry.v1 import api_pb2, api_pb2_grpc  # noqa: E402

SC_TELEMETRY_ADDR = "127.0.0.1:2942"
PASSPHRASE = os.environ.get("SC_TELEMETRY_PASSPHRASE", "")
DEBUG_STREAM = False
LOG_ALL_TELEMETRY = os.environ.get("SC_LOG_ALL_TELEMETRY", "0") == "1"

LATEST_JSON_PATH = BASE_DIR / "latest_frame.json"
TELEMETRY_LOG_PATH = BASE_DIR / "telemetry_log.json"
WRITE_INTERVAL_SEC = 0.5
PROFILES_DIR = BASE_DIR / "profiles"
HTTP_PORT = 8080


# ---------------------------------------------------------------------------
# Profile XML keybinding loader
# ---------------------------------------------------------------------------

# Maps a telemetry concept to the action name(s) in the Star Citizen profile.
# The first action found with a keyboard binding wins.
ACTION_MAP = {
    "gear": ["v_toggle_landing_system"],
    "vtol": ["v_vtol_toggle"],
    "ship_power": ["v_power_toggle"],
    "shield_generators": ["v_power_toggle_shields"],
    "weapons": ["v_power_toggle_weapons"],
    "engines": ["v_power_toggle_thrusters"],
    "decoy": ["v_weapon_countermeasure_decoy_launch"],
    "noise": ["v_weapon_countermeasure_noise_launch"],
    "light_amp": ["v_lights"],
    "master_mode": ["v_master_mode_cycle_long", "v_master_mode_cycle"],
    "coupled": ["v_ifcs_vector_decoupling_toggle"],
    "gimbal": ["v_weapon_gimbals_state_toggle"],
    "move_forward": ["v_strafe_forward"],
    "move_back": ["v_strafe_back"],
    "move_left": ["v_strafe_left"],
    "move_right": ["v_strafe_right"],
    "roll_left": ["v_roll_left"],
    "roll_right": ["v_roll_right"],
    "boost": ["v_afterburner", "v_boost"],
    "mining": ["v_toggle_mining_mode"],
    "scan": ["v_toggle_scan_mode"],
    "assign_weapons": ["v_engineering_assignment_weapons_increase"],
    "assign_engines": ["v_engineering_assignment_engine_increase"],
    "assign_shields": ["v_engineering_assignment_shields_increase"],
    # Optional concepts: lit only when the user binds a key in their profile
    # (quantum has a fallback of B, see FALLBACK_KEYS).
    "ifcs_esp": ["v_ifcs_toggle_esp"],
    "ifcs_gsafe": ["v_ifcs_toggle_gforce_safety"],
    "ifcs_stability": ["v_ifcs_stability_toggle"],
    "ifcs_gravity_comp": ["v_ifcs_gravity_compensation_toggle"],
    "ifcs_wind_comp": ["v_ifcs_wind_compensation_toggle"],
    "ifcs_proximity": ["v_ifcs_proximity_assist_toggle"],
    "ifcs_speed_limiter": ["v_ifcs_speed_limiter_toggle"],
    "doors": ["v_toggle_all_doors"],
    "door_locks": ["v_toggle_all_doorlocks"],
    "quantum": ["v_toggle_qdrive_engagement"],
}

# Boolean on/off concepts that have no fallback key: dark when unbound.
OPTIONAL_BOOL_CONCEPTS = (
    "ifcs_esp",
    "ifcs_gsafe",
    "ifcs_stability",
    "ifcs_gravity_comp",
    "ifcs_wind_comp",
    "ifcs_proximity",
    "ifcs_speed_limiter",
)

# All concepts without fallback keys (booleans plus doors).
OPTIONAL_CONCEPTS = OPTIONAL_BOOL_CONCEPTS + ("doors", "door_locks")

# Fallback keys if the XML cannot be read or an action is unbound.
FALLBACK_KEYS = {
    "gear": "N",
    "vtol": "K",
    "ship_power": "U",
    "shield_generators": "O",
    "weapons": "P",
    "engines": "I",
    "decoy": "H",
    "noise": "J",
    "light_amp": "L",
    "master_mode": "B",
    "coupled": "C",
    "gimbal": "G",
    "move_forward": "W",
    "move_back": "S",
    "move_left": "A",
    "move_right": "D",
    "roll_left": "Q",
    "roll_right": "E",
    "boost": "LSHIFT",
    "mining": "M",
    "scan": "V",
    "assign_weapons": "F5",
    "assign_engines": "F6",
    "assign_shields": "F7",
    # Quantum drive defaults to B (shared with master mode) when the
    # profile binds it to a mouse button or leaves it unbound.
    "quantum": "B",
}

# Modifier key names that the Chroma grid can light up
MODIFIER_KEYS = {
    "lshift": "LSHIFT",
}


def _base_key(binding: str) -> str | None:
    """Extract the main key from a binding like 'lalt+n' -> 'N'.

    Returns None for unbound (' ', ''), mouse, or non-keyboard inputs.
    """
    binding = binding.strip()
    if not binding:
        return None
    # Take the last component of a modifier combination
    parts = binding.split("+")
    key = parts[-1].strip()
    if not key:
        return None
    lower = key.lower()
    if lower in MODIFIER_KEYS:
        return MODIFIER_KEYS[lower]
    if lower.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 12:
        return key.upper()
    # Skip mouse buttons and other non-letter keys we do not light up
    if lower.startswith("mouse") or lower in ("mwheel_up", "mwheel_down"):
        return None
    # Single letters and digits are what the Chroma grid supports
    if len(key) == 1 and key.isalnum():
        return key.upper()
    return None


def list_profiles() -> list[str]:
    """Return sorted list of XML profile filenames in the profiles directory."""
    if not PROFILES_DIR.exists():
        return []
    return sorted(f.name for f in PROFILES_DIR.glob("*.xml"))


def load_keybinds(xml_path: Path) -> dict[str, str | None]:
    """Parse the profile XML and return {concept: KEY} using fallback defaults.

    If the file is missing or an action is unbound, the fallback key is used.
    Optional concepts (no fallback) stay None until bound in the profile.
    """
    binds: dict[str, str | None] = dict(FALLBACK_KEYS)
    for concept in OPTIONAL_CONCEPTS:
        binds[concept] = None
    if not xml_path.exists():
        print(f"Profile XML not found at {xml_path}; using fallback keybinds.")
        return binds
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError as exc:
        print(f"Could not parse {xml_path}: {exc}; using fallback keybinds.")
        return binds

    # Collect every action's keyboard binding, keyed by action name.
    action_keys: dict[str, str] = {}
    for action in tree.iter("action"):
        name = action.get("name")
        keyboard = action.get("keyboard")
        if not name or keyboard is None:
            continue
        key = _base_key(keyboard)
        if key and name not in action_keys:
            action_keys[name] = key

    for concept, action_names in ACTION_MAP.items():
        for action_name in action_names:
            if action_name in action_keys:
                binds[concept] = action_keys[action_name]
                break

    return binds


# ---------------------------------------------------------------------------
# Shared state for keybinds (updated when profile changes)
# ---------------------------------------------------------------------------

_keybinds_lock = threading.Lock()
_keybinds: dict[str, str | None] = {
    **FALLBACK_KEYS,
    **{concept: None for concept in OPTIONAL_CONCEPTS},
}
_active_profile: str = ""


def get_keybinds() -> dict[str, str | None]:
    with _keybinds_lock:
        return dict(_keybinds)


def get_active_profile() -> str:
    with _keybinds_lock:
        return _active_profile


def set_active_profile(name: str) -> bool:
    """Switch to a different profile. Returns True if the profile exists."""
    global _keybinds, _active_profile
    if not name.endswith(".xml"):
        name += ".xml"
    xml_path = PROFILES_DIR / name
    if not xml_path.exists():
        return False
    binds = load_keybinds(xml_path)
    with _keybinds_lock:
        _keybinds = binds
        _active_profile = name
    print(f"Active profile: {name}")
    print(f"  Keybinds: {binds}")
    return True


# Initialize with the default profile
_default = PROFILES_DIR / "defaultProfile.xml"
if _default.exists():
    set_active_profile("defaultProfile.xml")
else:
    profiles = list_profiles()
    if profiles:
        set_active_profile(profiles[0])
    else:
        print(f"No profiles found in {PROFILES_DIR}; using fallback keybinds.")


def current_keys() -> dict[str, str | None]:
    """Convenience: return the currently active keybinds."""
    return get_keybinds()


POWER_BOOL_NAMES = (
    "powerplants",
    "powered",
    "power_enabled",
    "enabled",
    "is_powered",
    "active",
    "online",
)

POWER_SUBSYSTEM_NAMES = (
    "powerplants",
    "engines",
    "weapons",
    "coolers",
    "life_support",
    "gravity_generators",
    "sensors",
    "shield_generators",
    "shield_emitters",
)


CHROMA_URL = "http://localhost:54235/razer/chromasdk"
ROWS, COLS = 6, 22

RED = (255, 0, 0)
GREEN = (0, 255, 0)
BLUE = (0, 0, 255)
AMBER = (255, 120, 0)
WHITE = (255, 255, 255)
DIM = (10, 10, 10)
OFF = (0, 0, 0)

# Key name -> (row, column) in Razer's 6 x 22 keyboard grid
KEYS = {"ESC": (0, 1), "SPACE": (5, 7), "LSHIFT": (4, 1)}
KEYS.update({f"F{n}": (0, n + 2) for n in range(1, 13)})
KEYS.update({k: (1, c) for c, k in enumerate("1234567890", start=2)})
KEYS.update({k: (2, c) for c, k in enumerate("QWERTYUIOP", start=2)})
KEYS.update({k: (3, c) for c, k in enumerate("ASDFGHJKL", start=2)})
KEYS.update({k: (4, c) for c, k in enumerate("ZXCVBNM", start=3)})


def _bgr(rgb):
    """Chroma wants colours as a single integer in BGR order."""
    r, g, b = rgb
    return r | (g << 8) | (b << 16)


class ChromaKeyboard:
    def __init__(self, title="SC Telemetry Lights"):
        app = {
            "title": title,
            "description": "Keyboard status lights",
            "author": {"name": "Me", "contact": "me@example.com"},
            "device_supported": ["keyboard"],
            "category": "application",
        }
        reply = requests.post(CHROMA_URL, json=app, timeout=3).json()
        if "uri" not in reply:
            raise RuntimeError(f"Chroma refused the session: {reply}")
        self.uri = reply["uri"]
        self.grid = [[0] * COLS for _ in range(ROWS)]

        # The session closes if it gets no heartbeat, so send one in the background
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._thread.start()
        time.sleep(1.5)  # give the new session time to become ready

    def _heartbeat(self):
        while not self._stop.wait(1.0):
            try:
                requests.put(f"{self.uri}/heartbeat", timeout=2)
            except requests.RequestException:
                pass

    def fill(self, rgb):
        self.grid = [[_bgr(rgb)] * COLS for _ in range(ROWS)]

    def set_key(self, name, rgb):
        key = name.upper()
        if key not in KEYS:
            return
        row, col = KEYS[key]
        self.grid[row][col] = _bgr(rgb)

    def apply(self):
        """Send the current colours to the keyboard."""
        body = {"effect": "CHROMA_CUSTOM", "param": self.grid}
        reply = requests.put(f"{self.uri}/keyboard", json=body, timeout=2).json()
        if reply.get("result") != 0:
            print(f"Chroma error: {reply}")

    def close(self):
        self._stop.set()
        self._thread.join(timeout=3)
        try:
            requests.delete(self.uri, timeout=2)
        except requests.RequestException:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


VK_LEFT_ALT = 0xA4  # Windows key codes
VK_RIGHT_ALT = 0xA5
VK_F = 0x46
VK_F5 = 0x74
VK_F6 = 0x75
VK_F7 = 0x76
VK_F8 = 0x77

# F5-F8 press telemetry logger: dumps power/allocation fields when these keys are pressed.
# Disable with SC_DEBUG_FKEYS=0
DEBUG_FKEYS = os.environ.get("SC_DEBUG_FKEYS", "1") == "1"
FKEY_DEBUG = {
    VK_F5: "F5 (weapons power)",
    VK_F6: "F6 (engines power)",
    VK_F7: "F7 (shields power)",
    VK_F8: "F8 (assignment reset)",
}
POWER_DEBUG_KEYWORDS = ("power", "engineer", "assign", "alloc", "capacitor", "weight")
_key_prev_state: dict[int, bool] = {}


def key_is_held(code: int) -> bool:
    """True while the key is down, also when the game has focus."""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(code) & 0x8000)


def key_pressed(code: int) -> bool:
    """True on the transition from key up to key down (rising edge)."""
    if sys.platform != "win32":
        return False
    down = bool(ctypes.windll.user32.GetAsyncKeyState(code) & 0x8000)
    prev = _key_prev_state.get(code, False)
    _key_prev_state[code] = down
    return down and not prev


def flatten_dict(obj, prefix: str = "") -> dict:
    """Flatten a nested dict into dot-path keys for debugging."""
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            out.update(flatten_dict(v, key))
    elif isinstance(obj, list):
        out[prefix] = json.dumps(obj)
    else:
        out[prefix] = obj
    return out


def log_fkey_frame(frame, pressed: list[int]) -> None:
    """Dump the full telemetry frame when F5-F8 is pressed, marking power fields with *."""
    names = ", ".join(FKEY_DEBUG[vk] for vk in pressed)
    frame_dict = MessageToDict(frame, preserving_proto_field_name=True)
    flat = flatten_dict(frame_dict)
    seq = frame_dict.get("header", {}).get("sequence", "?")
    print(f"\n--- F-key telemetry [{names}] seq {seq} ({len(flat)} fields) ---")
    for k, v in sorted(flat.items()):
        marker = "*" if any(kw in k.lower() for kw in POWER_DEBUG_KEYWORDS) else " "
        print(f" {marker} {k} = {v}")


def _find_mode_field(msg, path: str, words: tuple[str, ...]):
    """Search the data for an on/off field whose name contains one of the words."""
    for field in msg.DESCRIPTOR.fields:
        if _is_repeated(field):
            continue
        name = field.name.lower()
        here = f"{path}.{field.name}"
        if _is_message(field):
            if any(word in name for word in words):
                # e.g. ifcs_coupled.enabled. When off, the value is left out and reads False
                sub = getattr(msg, field.name)
                for leaf in ("enabled", "active"):
                    if leaf in sub.DESCRIPTOR.fields_by_name:
                        return f"{here}.{leaf}", name, getattr(sub, leaf)
            if msg.HasField(field.name):
                found = _find_mode_field(getattr(msg, field.name), here, words)
                if found:
                    return found
        elif any(word in name for word in words) and (
            field.enum_type is not None or isinstance(getattr(msg, field.name), bool)
        ):
            value = getattr(msg, field.name)
            if field.enum_type is not None:
                known = field.enum_type.values_by_number.get(value)
                value = known.name if known else str(value)
            return here, name, value
    return None


def extract_coupled_state(frame) -> tuple[bool | None, str]:
    """Return (True if coupled, False if not, None if unknown) and what was read."""
    found = _find_mode_field(frame, "frame", ("coupl", "cpld"))
    if not found:
        return None, "no coupled field found"
    path, name, raw = found
    info = f"{path} = {raw}"
    text = str(raw).upper()
    if text.endswith("DECOUPLED"):
        return False, info
    if text.endswith("COUPLED"):
        return True, info
    state = raw if isinstance(raw, bool) else _annunciator_to_bool(text)
    if state is not None and "decoupl" in name:
        state = not state
    return state, info


def extract_cruise_state(frame) -> tuple[bool | None, str]:
    """Return (True if cruise is on, False if off, None if unknown) and what was read."""
    found = _find_mode_field(frame, "frame", ("cruise",))
    if not found:
        return None, "no cruise field found"
    path, _, raw = found
    state = raw if isinstance(raw, bool) else _annunciator_to_bool(raw)
    return state, f"{path} = {raw}"


LOW_VITAL_LEVEL = 0.25  # flash below 25%


def _find_level(msg, path: str, words: tuple[str, ...]):
    """Search the data for a number whose name contains one of the words."""
    for field in msg.DESCRIPTOR.fields:
        if _is_repeated(field):
            continue
        name = field.name.lower()
        here = f"{path}.{field.name}"
        value = getattr(msg, field.name)
        matched = any(word in name for word in words)
        if _is_message(field):
            if not msg.HasField(field.name):
                continue
            if matched:
                for leaf in ("level", "value", "current", "ratio"):
                    if leaf in value.DESCRIPTOR.fields_by_name:
                        return f"{here}.{leaf}", getattr(value, leaf)
            found = _find_level(value, here, words)
            if found:
                return found
        elif matched and field.enum_type is None and type(value) in (int, float):
            return here, value
    return None


def extract_low_vitals(frame) -> tuple[bool, str]:
    """Return (True if hydration or hunger is below the limit, what was read)."""
    low = False
    notes = []
    for label, words in (("Hydration", ("hydration", "thirst")), ("Hunger", ("hunger",))):
        found = _find_level(frame, "frame", words)
        if not found:
            notes.append(f"{label}: not found")
            continue
        path, raw = found
        # thirst.current and hunger.current are percentages (0-100)
        level = raw / 100.0
        is_low = level < LOW_VITAL_LEVEL
        low = low or is_low
        notes.append(f"{label}: {'LOW' if is_low else 'ok'} ({path})")
    return low, " | ".join(notes)


def extract_master_mode(frame) -> tuple[str | None, str]:
    """Return ("SCM", "NAV" or None if unknown) and what was read."""
    found = _find_gear_field(frame, "frame", word="master")
    if not found:
        return None, "no master mode field found"
    path, raw = found
    name = raw.upper()
    mode = "SCM" if "SCM" in name else "NAV" if "NAV" in name else None
    return mode, f"{path} = {raw}"


def extract_light_amp_state(frame) -> tuple[bool | None, str]:
    """Return (True if light amplification is on, False if off, None if unknown)."""
    found = _find_mode_field(frame, "frame", ("light_amplification",))
    if not found:
        return None, "no light amplification field found"
    path, _, raw = found
    state = raw if isinstance(raw, bool) else _annunciator_to_bool(raw)
    return state, f"{path} = {raw}"


def extract_ship_lights_state(frame) -> tuple[bool | None, str]:
    """Return (True if ship lights are on, False if off, None if unknown)."""
    vehicle = getattr(frame, "vehicle", None)
    found = (
        _find_mode_field(vehicle, "frame.vehicle", ("lights_enabled",))
        if vehicle is not None
        else None
    ) or _find_mode_field(frame, "frame", ("lights_enabled",))
    if not found:
        return None, "no lights_enabled field found"
    path, _, raw = found
    state = raw if isinstance(raw, bool) else _annunciator_to_bool(raw)
    return state, f"{path} = {raw}"


def extract_gimbal_state(frame) -> bool | None:
    """Return True if gimbals are locked, False if not, None if there is no weapon data."""
    if not _has_field(frame, "weapons"):
        return None
    # When off, the value (or all of settings) is left out, which reads as False
    return bool(frame.weapons.settings.gimbals_locked)


def extract_countermeasure_count(frame, wanted: str) -> int | None:
    """Return the DECOY or NOISE count, or None if the data has no such entry."""
    if not _has_field(frame, "weapons"):
        return None
    for item in frame.weapons.countermeasures:
        field = item.DESCRIPTOR.fields_by_name["type"]
        kind = item.type
        if field.enum_type is not None:
            known = field.enum_type.values_by_number.get(kind)
            kind = known.name if known else ""
        if wanted in str(kind).upper():
            return item.amount
    return None


def count_colour(count: int | None, full: int) -> tuple[int, int, int]:
    if not count:  # 0 (shown as a dash) or no data
        return AMBER
    shade = round(255 * max(0, min(count, full)) / full)
    return (shade, shade, shade)


def extract_ship_power(frame) -> bool | None:
    """Return True if the ship is on, False if off, None if there is no ship data."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    # When the ship is off, powerplants (or all of power) is left out, which reads as False
    return bool(vehicle.state.power.powerplants)


def extract_boost_state(frame) -> float | None:
    """Return boost reserve level (0.0-1.0), or None if not available."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    state = vehicle.state
    if not _has_field(state, "flight"):
        return None
    flight = state.flight
    if not _has_field(flight, "instruments"):
        return None
    inst = flight.instruments
    if not _has_field(inst, "boost"):
        return None
    boost = inst.boost
    if not _has_field(boost, "reserves"):
        return None
    reserves = boost.reserves
    if isinstance(reserves, (int, float)):
        value = float(reserves)
        if value > 1.0:  # some builds send 0-100 instead of 0-1
            value /= 100.0
        return max(0.0, min(1.0, value))
    return None


def extract_operator_mode(frame) -> str | None:
    """Return the actor's operator mode enum name (e.g. MINING, SCAN), or None."""
    actor = getattr(frame, "actor", None)
    if not _has_field(actor, "state"):
        return None
    state = actor.state
    if not _has_field(state, "operator_mode"):
        return None
    field = state.DESCRIPTOR.fields_by_name["operator_mode"]
    raw = state.operator_mode
    if field.enum_type is not None:
        known = field.enum_type.values_by_number.get(raw)
        return known.name if known else None
    return str(raw) if raw else None


def _mode_active(mode: str | None, words: tuple[str, ...]) -> bool | None:
    """True if the operator mode name contains any of the words, False if not,
    None if the mode is unknown."""
    if mode is None:
        return None
    name = mode.upper()
    return any(w in name for w in words)


def extract_annunciator(frame, name: str) -> str | None:
    """Return an annunciator enum short name (e.g. NOMINAL, MINOR_ON), or None."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    state = vehicle.state
    if not _has_field(state, "annunciators"):
        return None
    ann = state.annunciators
    if not _has_field(ann, name):
        return None
    field = ann.DESCRIPTOR.fields_by_name[name]
    raw = getattr(ann, name)
    if field.enum_type is not None:
        known = field.enum_type.values_by_number.get(raw)
        return known.name if known else None
    return str(raw) if raw else None


def annunciator_colour(state_name: str | None) -> tuple[int, int, int]:
    """Map an annunciator level to a key colour: OFF=red, MINOR=amber,
    NOMINAL=green, anything higher=white, unknown=dim."""
    if state_name is None:
        return DIM
    name = state_name.upper().replace("ANNUNCIATOR_STATE_", "")
    if not name or name == "UNSPECIFIED":
        return DIM
    if name == "OFF":
        return RED
    if "MINOR" in name:
        return AMBER
    if "NOMINAL" in name:
        return GREEN
    return WHITE


def extract_ifcs_state(frame, name: str) -> bool | None:
    """Return the enabled state of an IFCS setting (e.g. 'ifcs_esp'), or None."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    state = vehicle.state
    if not _has_field(state, "flight"):
        return None
    flight = state.flight
    if not _has_field(flight, "settings"):
        return None
    settings = flight.settings
    if not _has_field(settings, name):
        return None
    sub = getattr(settings, name)
    for leaf in ("enabled", "active"):
        if leaf in sub.DESCRIPTOR.fields_by_name:
            return bool(getattr(sub, leaf))
    return None


def extract_doors_state(frame) -> tuple[str | None, str | None]:
    """Return (open_state, lock_state) short enum names, or (None, None)."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None, None
    state = vehicle.state
    if not _has_field(state, "doors"):
        return None, None
    doors = state.doors
    result: list[str | None] = []
    for name in ("open_state", "lock_state"):
        if not _has_field(doors, name):
            result.append(None)
            continue
        field = doors.DESCRIPTOR.fields_by_name[name]
        raw = getattr(doors, name)
        if field.enum_type is not None:
            known = field.enum_type.values_by_number.get(raw)
            result.append(known.name if known else None)
        else:
            result.append(str(raw) if raw else None)
    return result[0], result[1]


def extract_quantum_state(frame) -> str | None:
    """Return the quantum travel state short name (e.g. IDLE, ENGAGED), or None."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    state = vehicle.state
    if not _has_field(state, "quantum_travel"):
        return None
    qt = state.quantum_travel
    if not _has_field(qt, "state"):
        return None
    field = qt.DESCRIPTOR.fields_by_name["state"]
    raw = qt.state
    if field.enum_type is not None:
        known = field.enum_type.values_by_number.get(raw)
        return known.name if known else None
    return str(raw) if raw else None


def door_colour(state_name: str | None) -> tuple[int, int, int]:
    """DOOR_OPEN_STATE: CLOSED=green (secured), OPENED=amber, unknown=dim."""
    if state_name is None:
        return DIM
    name = state_name.upper().replace("DOOR_OPEN_STATE_", "")
    if "CLOSE" in name:
        return GREEN
    if "OPEN" in name:
        return AMBER
    return DIM


def lock_colour(state_name: str | None) -> tuple[int, int, int]:
    """DOOR_LOCK_STATE: LOCKED=green, UNLOCKED=red, unknown=dim."""
    if state_name is None:
        return DIM
    name = state_name.upper().replace("DOOR_LOCK_STATE_", "")
    if "UNLOCK" in name:
        return RED
    if "LOCK" in name:
        return GREEN
    return DIM


def quantum_style(state_name: str | None) -> tuple[tuple[int, int, int] | None, bool]:
    """QUANTUM_TRAVEL_STATE -> (colour, blinking) for the quantum key.

    Returns (None, False) for IDLE, no data, or unrecognized states, meaning
    'leave the key's own colour' — on B that is the master mode colour
    (SCM=red, NAV=blue). Active states override it:
    aligning=blue blinking, traveling/engaged=green, cooldown=amber blinking.
    """
    if state_name is None:
        return None, False
    name = state_name.upper().replace("QUANTUM_TRAVEL_STATE_", "")
    if "TRAVEL" in name or "ENGAGE" in name or "ACTIVE" in name:
        return GREEN, False
    if "ALIGN" in name:
        return BLUE, True
    if "COOLDOWN" in name:
        return AMBER, True
    if "SPOOL" in name or "CHARGE" in name:
        return BLUE, True
    return None, False  # IDLE (charging) and anything unrecognized: no override


class KeyLights:
    """Draws the keys in a background thread. Errors never stop the telemetry."""

    def __init__(self):
        self.keyboard = None
        self.states = {}
        self.gear = None
        self.coupled = None
        self.cruise = None
        self.low_vitals = False
        self.master_mode = None
        self.light_amp = None
        self.ship_lights = None
        self.gimbals = None
        self.decoys = None
        self.noise = None
        self.ship_on = None
        self.vtol = None
        self.boost = None
        self.mining = None
        self.scan = None
        self.assign_weapons = None
        self.assign_engines = None
        self.assign_shields = None
        self.extra: dict = {}
        self._stop = threading.Event()
        try:
            self.keyboard = ChromaKeyboard()
        except Exception as exc:
            print(f"Keyboard lights disabled: {exc}")
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def show(self, states: dict[str, bool | None], gear: str | None = None, coupled: bool | None = None,
             cruise: bool | None = None, low_vitals: bool = False,
             master_mode: str | None = None,
             light_amp: bool | None = None,
             ship_lights: bool | None = None,
             gimbals: bool | None = None,
             decoys: int | None = None,
             noise: int | None = None,
             ship_on: bool | None = None,
             vtol: str | None = None,
             boost: float | None = None,
             mining: bool | None = None,
             scan: bool | None = None,
             assign_weapons: str | None = None,
             assign_engines: str | None = None,
             assign_shields: str | None = None,
             extra: dict | None = None) -> None:
        self.states = dict(states)
        self.gear = gear
        self.coupled = coupled
        self.cruise = cruise
        self.low_vitals = low_vitals
        self.master_mode = master_mode
        self.light_amp = light_amp
        self.ship_lights = ship_lights
        self.gimbals = gimbals
        self.decoys = decoys
        self.noise = noise
        self.ship_on = ship_on
        self.vtol = vtol
        self.boost = boost
        self.mining = mining
        self.scan = scan
        self.assign_weapons = assign_weapons
        self.assign_engines = assign_engines
        self.assign_shields = assign_shields
        self.extra = extra or {}

    def _run(self) -> None:
        sent = None
        while not self._stop.wait(0.05):
            kb = current_keys()
            subsystem_keys = {
                "shield_generators": kb["shield_generators"],
                "weapons": kb["weapons"],
                "engines": kb["engines"],
            }
            movement_keys = "".join(
                kb[k]
                for k in ("move_forward", "move_back", "move_left", "move_right", "roll_left", "roll_right")
            )
            blink_on = int(time.monotonic() / BLINK_SEC) % 2 == 0
            colours = {key: WHITE for key in movement_keys}
            for name, key in subsystem_keys.items():
                state = self.states.get(name)
                if self.ship_on is False:
                    state = False  # ship off: shields, weapons and engines are off too
                colours[key] = {True: GREEN, False: RED, None: AMBER}[state]
            colours[kb["ship_power"]] = {True: GREEN, False: RED, None: AMBER}[self.ship_on]
            colours[kb["coupled"]] = {True: GREEN, False: RED, None: AMBER}[
                self.extra.get("ifcs_speed_limiter") if key_is_held(VK_LEFT_ALT) else self.coupled
            ]
            colours[kb["master_mode"]] = MASTER_MODE_COLOURS[self.master_mode]
            colours[kb["light_amp"]] = {True: GREEN, False: RED, None: AMBER}[
                self.light_amp if key_is_held(VK_RIGHT_ALT) else self.ship_lights
            ]
            colours[kb["gimbal"]] = {True: GREEN, False: RED, None: AMBER}[self.gimbals]
            colours[kb["decoy"]] = count_colour(self.decoys, DECOY_FULL)
            colours[kb["noise"]] = count_colour(self.noise, NOISE_FULL)
            colour, blinking = GEAR_STYLES[self.gear]
            colours[kb["gear"]] = colour if blink_on or not blinking else OFF
            # VTOL uses the same colours as the gear, but stays off if the ship has none
            colour, blinking = GEAR_STYLES[self.vtol] if self.vtol else (OFF, False)
            colours[kb["vtol"]] = colour if blink_on or not blinking else OFF
            # Boost: white at full reserve, fading to black as it depletes
            if self.boost is not None:
                shade = round(255 * max(0.0, min(self.boost, 1.0)))
                colours[kb["boost"]] = (shade, shade, shade)
            else:
                colours[kb["boost"]] = DIM
            # Mining/salvage/refuel mode (M) and scan mode (V): green = active, red = off
            colours[kb["mining"]] = {True: GREEN, False: RED, None: AMBER}[self.mining]
            colours[kb["scan"]] = {True: GREEN, False: RED, None: AMBER}[self.scan]
            # Engineering power levels (F5/F6/F7) from the wpn/thr/shld annunciators
            colours[kb["assign_weapons"]] = annunciator_colour(self.assign_weapons)
            colours[kb["assign_engines"]] = annunciator_colour(self.assign_engines)
            colours[kb["assign_shields"]] = annunciator_colour(self.assign_shields)
            # Optional profile-bound indicators: only lit when the user bound a key
            for concept in OPTIONAL_BOOL_CONCEPTS:
                key = kb.get(concept)
                if not key:
                    continue
                if concept == "ifcs_speed_limiter" and key == kb["coupled"]:
                    continue
                colours[key] = {True: GREEN, False: RED, None: DIM}[self.extra.get(concept)]
            key = kb.get("doors")
            if key:
                colours[key] = door_colour(self.extra.get("doors_open"))
            key = kb.get("door_locks")
            if key:
                colours[key] = lock_colour(self.extra.get("doors_locked"))
            key = kb.get("quantum")
            if key:
                colour, blinking = quantum_style(self.extra.get("quantum_state"))
                if colour is not None:
                    colours[key] = colour if blink_on or not blinking else OFF
            background = DIM
            if self.low_vitals and not blink_on:
                # flash: every key goes dark, then returns in its own colour
                background = OFF
                colours = {key: OFF for key in colours}
            if key_is_held(VK_F):
                # only F stays lit while it is held
                background = OFF
                colours = {"F": DIM}
            if (background, colours) == sent:
                continue
            try:
                self.keyboard.fill(background)
                for key, value in colours.items():
                    self.keyboard.set_key(key, value)
                self.keyboard.apply()
                sent = (background, colours)
            except Exception as exc:
                print(f"Keyboard update failed: {exc}")
                self._stop.wait(2)

    def close(self) -> None:
        if self.keyboard is not None:
            self._stop.set()
            self._thread.join(timeout=3)
            self.keyboard.close()


BLINK_SEC = 0.4
# gear state -> (colour, blinking)
GEAR_STYLES = {
    "RETRACTED": (RED, False),
    "DEPLOYED": (GREEN, False),
    "RETRACTING": (RED, True),
    "DEPLOYING": (GREEN, True),
    None: (AMBER, False),
}

MASTER_MODE_COLOURS = {"SCM": RED, "NAV": BLUE, None: AMBER}
DECOY_FULL = 50  # this many or more is full white, 0 is amber
NOISE_FULL = 10


def _find_gear_field(msg, path: str, inside_gear: bool = False, word: str = "gear"):
    """Search for an enum or text field belonging to the given word (landing gear by default)."""
    for field, value in ((f, getattr(msg, f.name)) for f in msg.DESCRIPTOR.fields):
        if _is_repeated(field):
            continue
        is_gear = inside_gear or word in field.name.lower()
        here = f"{path}.{field.name}"
        if _is_message(field):
            if msg.HasField(field.name):
                found = _find_gear_field(value, here, is_gear, word)
                if found:
                    return found
        elif is_gear and field.enum_type is not None:
            known = field.enum_type.values_by_number.get(value)
            return here, known.name if known else str(value)
        elif is_gear and isinstance(value, str):
            return here, value
    return None


def deployment_state(raw: str) -> str | None:
    """Turn a gear or VTOL value name into RETRACTED, DEPLOYED, RETRACTING or DEPLOYING."""
    name = raw.upper()
    for state, words in (
        ("RETRACTING", ("RETRACTING",)),
        ("DEPLOYING", ("DEPLOYING", "EXTENDING", "LOWERING")),
        ("RETRACTED", ("RETRACTED", "_UP")),
        ("DEPLOYED", ("DEPLOYED", "EXTENDED", "_DOWN")),
    ):
        if any(word in name for word in words):
            return state
    return None


def extract_vtol_state(frame) -> str | None:
    """Return the VTOL state, or None if the ship has no VTOL (a dash on the dashboard)."""
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None
    flight_state = vehicle.state.flight.state
    field = flight_state.DESCRIPTOR.fields_by_name.get("vtol")
    if field is None or field.enum_type is None:
        return None
    known = field.enum_type.values_by_number.get(flight_state.vtol)
    return deployment_state(known.name) if known else None


def extract_gear_state(frame) -> tuple[str | None, str]:
    """Return (gear state or None, description of what was read)."""
    vehicle = getattr(frame, "vehicle", None)
    found = _find_gear_field(vehicle, "vehicle") if vehicle is not None else None
    if not found:
        return None, "no landing gear field found"
    path, raw = found
    state = deployment_state(raw)
    if state is None:
        return None, f"{path} = {raw} (not recognised)"
    return state, f"{path} = {raw}"


def find_service_stub(stub_module) -> type:
    for name in dir(stub_module):
        if name.endswith("Stub"):
            return getattr(stub_module, name)
    raise RuntimeError("No gRPC Stub found in api_pb2_grpc.py")


def find_stream_method(stub) -> object:
    for attr in ("TelemetryStream", "StreamTelemetry", "SubscribeTelemetry"):
        if hasattr(stub, attr):
            return getattr(stub, attr)
    for name in dir(stub):
        if not name.startswith("_") and "Stream" in name:
            return getattr(stub, name)
    raise RuntimeError("No streaming RPC method found on gRPC stub")


def build_stream_request() -> object:
    req_cls = getattr(api_pb2, "TelemetryStreamRequest", None)
    if req_cls is not None:
        return req_cls()
    for name in dir(api_pb2):
        if name.endswith("Request"):
            return getattr(api_pb2, name)()
    raise RuntimeError("No request message found in api_pb2.py")


def _is_repeated(field) -> bool:
    if hasattr(field, "is_repeated"):
        return bool(field.is_repeated)
    return getattr(field, "label", None) == FieldDescriptor.LABEL_REPEATED


def _is_message(field) -> bool:
    if field.message_type is not None:
        return True
    return getattr(field, "type", None) == FieldDescriptor.TYPE_MESSAGE


def _has_field(msg, name: str) -> bool:
    if msg is None:
        return False
    fields_by_name = msg.DESCRIPTOR.fields_by_name
    if name not in fields_by_name:
        return False
    field = fields_by_name[name]

    if _is_repeated(field):
        return len(getattr(msg, name)) > 0

    try:
        return bool(msg.HasField(name))
    except ValueError:
        return getattr(msg, name) is not None


def _find_power_bool(msg) -> bool | None:
    if msg is None:
        return None

    for name in POWER_BOOL_NAMES:
        if _has_field(msg, name):
            val = getattr(msg, name)
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return val > 0

    for field in msg.DESCRIPTOR.fields:
        if _is_message(field) and not _is_repeated(field):
            if _has_field(msg, field.name):
                found = _find_power_bool(getattr(msg, field.name))
                if found is not None:
                    return found

    return None


def _annunciator_to_bool(enum_value) -> bool | None:
    if enum_value is None:
        return None
    name = str(enum_value).upper()
    if not name or name.endswith("UNSPECIFIED"):
        return None
    if name.endswith("_OFF") or name == "OFF":
        return False
    return True


def _status_label(value: bool | None) -> str:
    if value is True:
        return "ON"
    if value is False:
        return "OFF"
    return "?"


def extract_subsystem_states(frame) -> dict[str, bool | None]:
    """Return True (ON), False (OFF), or None (?) for each subsystem in VehicleState.power."""
    states: dict[str, bool | None] = {name: None for name in POWER_SUBSYSTEM_NAMES}
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return states

    state = vehicle.state
    if not _has_field(state, "power"):
        return states

    power = state.power
    for name in POWER_SUBSYSTEM_NAMES:
        if _has_field(power, name):
            val = getattr(power, name)
            if isinstance(val, bool):
                states[name] = val
    return states


def format_subsystems(states: dict[str, bool | None]) -> str:
    return " | ".join(f"{name}: {_status_label(states[name])}" for name in POWER_SUBSYSTEM_NAMES)


def extract_power_state(frame) -> tuple[bool | None, str]:
    vehicle = getattr(frame, "vehicle", None)
    if not _has_field(vehicle, "state"):
        return None, "NO_VEHICLE"

    state = vehicle.state

    if _has_field(state, "power"):
        power = state.power

        if _has_field(power, "powerplants"):
            val = getattr(power, "powerplants")
            if isinstance(val, bool):
                return val, "state.power.powerplants"

        detected = _find_power_bool(power)
        if detected is not None:
            return detected, "state.power"

        subsystem_vals = [
            getattr(power, name)
            for name in POWER_SUBSYSTEM_NAMES
            if _has_field(power, name) and isinstance(getattr(power, name), bool)
        ]
        if subsystem_vals:
            return any(subsystem_vals), "state.power.subsystems"

        for field_desc, value in power.ListFields():
            if isinstance(value, bool):
                return value, f"state.power.{field_desc.name}"
            if isinstance(value, (int, float)) and (
                "ratio" in field_desc.name or "output" in field_desc.name
            ):
                return value > 0.0, f"state.power.{field_desc.name}"

    if _has_field(state, "annunciators"):
        ann = state.annunciators
        if _has_field(ann, "pwr"):
            raw_val = getattr(ann, "pwr")
            field_desc = ann.DESCRIPTOR.fields_by_name["pwr"]
            enum_name = (
                field_desc.enum_type.values_by_number[raw_val].name
                if field_desc.enum_type and raw_val in field_desc.enum_type.values_by_number
                else str(raw_val)
            )
            parsed = _annunciator_to_bool(enum_name)
            if parsed is not None:
                return parsed, f"annunciators.pwr ({enum_name})"

    return None, "UNKNOWN"


def write_latest_frame_json(frame_dict: dict, frame_count: int) -> None:
    """Atomically write latest_frame.json so the browser never reads a partial write."""
    envelope = {
        "frame_count": frame_count,
        "updated_at_unix_ms": int(time.time() * 1000),
        "frame": frame_dict,
    }
    tmp_path = LATEST_JSON_PATH.with_name(f".{LATEST_JSON_PATH.name}.tmp")
    tmp_path.write_text(json.dumps(envelope, separators=(",", ":")), encoding="utf-8")
    tmp_path.replace(LATEST_JSON_PATH)


class TelemetryJsonLog:
    """Maintains a valid JSON array of complete incoming telemetry frames."""

    def __init__(self, path: Path):
        self.has_records = False
        self._insert_at = 1
        if path.exists() and path.stat().st_size:
            with path.open("rb") as existing:
                content = existing.read()
            stripped = content.strip()
            if not stripped.startswith(b"[") or not stripped.endswith(b"]"):
                raise ValueError(f"Existing telemetry log is not a JSON array: {path}")
            self.has_records = bool(stripped[1:-1].strip())
            self.file = path.open("r+b")
            leading = len(content) - len(content.lstrip())
            self._insert_at = leading + len(stripped) - 1
            self.file.seek(self._insert_at)
            self.file.truncate()
            self.file.write(b"]")
        else:
            self.file = path.open("w+b")
            self.file.write(b"[]")
        self.file.flush()

    def write(self, frame, frame_count: int) -> None:
        envelope = {
            "frame_count": frame_count,
            "received_at_unix_ms": int(time.time() * 1000),
            "frame": MessageToDict(frame, preserving_proto_field_name=True),
        }
        record = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        self.file.seek(self._insert_at)
        prefix = b"," if self.has_records else b""
        self.file.write(prefix + record + b"]")
        self._insert_at = self.file.tell() - 1
        self.has_records = True
        self.file.flush()

    def close(self) -> None:
        self.file.close()


# ---------------------------------------------------------------------------
# HTTP server: serves the dashboard and profile API
# ---------------------------------------------------------------------------

class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # suppress request logging

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str):
        if not path.exists():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/profiles":
            self._send_json({
                "profiles": list_profiles(),
                "active": get_active_profile(),
            })
        elif path in ("/api/latest_frame", "/latest_frame.json"):
            self._send_file(LATEST_JSON_PATH, "application/json")
        elif path == "/" or path == "/Dashboard.html":
            self._send_file(BASE_DIR / "Dashboard.html", "text/html")
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/profile":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                name = data.get("profile", "")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid JSON"}, 400)
                return
            if set_active_profile(name):
                self._send_json({"ok": True, "active": get_active_profile()})
            else:
                self._send_json({"error": f"profile not found: {name}"}, 404)
        else:
            self.send_error(404)


def start_http_server() -> HTTPServer:
    server = HTTPServer(("127.0.0.1", HTTP_PORT), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Dashboard: http://127.0.0.1:{HTTP_PORT}/")
    return server


def main() -> None:
    stub_cls = find_service_stub(api_pb2_grpc)
    request = build_stream_request()
    metadata = [("authorization", f"Bearer {PASSPHRASE}")] if PASSPHRASE else []

    last_state: bool | None = None
    last_source = ""
    last_subsystems: dict[str, bool | None] = {name: None for name in POWER_SUBSYSTEM_NAMES}
    subsystems_initialized = False
    last_summary: str | None = None
    last_heartbeat_print = 0.0
    last_json_write = 0.0
    frame_count = 0
    last_gear_info = ""
    last_coupled_info = ""
    last_cruise_info = ""
    last_ship_on: bool | None = None
    last_vitals_info = ""
    last_mode_info = ""
    last_light_info = ""
    last_ship_lights_info = ""
    last_quantum_state: str | None = None

    server = start_http_server()

    lights = KeyLights()
    lights.show({})  # amber until the first frame arrives

    telemetry_log = TelemetryJsonLog(TELEMETRY_LOG_PATH) if LOG_ALL_TELEMETRY else None
    if telemetry_log is not None:
        print(f"Logging all telemetry to {TELEMETRY_LOG_PATH}")

    try:
        while True:
            try:
                with grpc.insecure_channel(SC_TELEMETRY_ADDR) as channel:
                    stub = stub_cls(channel)
                    stream_fn = find_stream_method(stub)
                    print(f"Connected; streaming from {SC_TELEMETRY_ADDR}...")
                    print(f"Writing dashboard frames to {LATEST_JSON_PATH}")

                    for frame in stream_fn(request, metadata=metadata):
                        frame_count += 1
                        if telemetry_log is not None:
                            telemetry_log.write(frame, frame_count)
                        if DEBUG_FKEYS:
                            pressed = [vk for vk in FKEY_DEBUG if key_pressed(vk)]
                            if pressed:
                                log_fkey_frame(frame, pressed)
                        powered, source = extract_power_state(frame)
                        subsystems = extract_subsystem_states(frame)
                        gear, gear_info = extract_gear_state(frame)
                        coupled, coupled_info = extract_coupled_state(frame)
                        cruise, cruise_info = extract_cruise_state(frame)
                        low_vitals, vitals_info = extract_low_vitals(frame)
                        master_mode, mode_info = extract_master_mode(frame)
                        light_amp, light_info = extract_light_amp_state(frame)
                        ship_lights, ship_lights_info = extract_ship_lights_state(frame)
                        operator_mode = extract_operator_mode(frame)
                        mining_active = _mode_active(operator_mode, ("MINING", "SALVAGE", "REFUEL"))
                        scan_active = _mode_active(operator_mode, ("SCAN",))
                        doors_open, doors_locked = extract_doors_state(frame)
                        quantum_state = extract_quantum_state(frame)
                        extra = {
                            "ifcs_esp": extract_ifcs_state(frame, "ifcs_esp"),
                            "ifcs_gsafe": extract_ifcs_state(frame, "ifcs_g_safe"),
                            "ifcs_stability": extract_ifcs_state(frame, "ifcs_stability"),
                            "ifcs_gravity_comp": extract_ifcs_state(frame, "ifcs_gravity_compensation"),
                            "ifcs_wind_comp": extract_ifcs_state(frame, "ifcs_wind_compensation"),
                            "ifcs_proximity": extract_ifcs_state(frame, "ifcs_proximity_assist"),
                            "ifcs_speed_limiter": extract_ifcs_state(frame, "ifcs_speed_limiter"),
                            "doors_open": doors_open,
                            "doors_locked": doors_locked,
                            "quantum_state": quantum_state,
                        }
                        lights.show(
                            subsystems, gear, coupled, cruise, low_vitals, master_mode,
                            light_amp, ship_lights, extract_gimbal_state(frame),
                            extract_countermeasure_count(frame, "DECOY"),
                            extract_countermeasure_count(frame, "NOISE"),
                            extract_ship_power(frame),
                            extract_vtol_state(frame),
                            extract_boost_state(frame),
                            mining_active,
                            scan_active,
                            extract_annunciator(frame, "wpn"),
                            extract_annunciator(frame, "thr"),
                            extract_annunciator(frame, "shld"),
                            extra=extra,
                        )
                        ship_on = extract_ship_power(frame)
                        if ship_on != last_ship_on:
                            last_ship_on = ship_on
                            print(f"SHIP: {_status_label(ship_on)}")
                        if ship_lights_info != last_ship_lights_info:
                            last_ship_lights_info = ship_lights_info
                            print(f"Ship lights: {ship_lights_info}")
                        if light_info != last_light_info:
                            last_light_info = light_info
                            print(f"Light amplification: {light_info}")
                        if mode_info != last_mode_info:
                            last_mode_info = mode_info
                            print(f"Master mode: {mode_info}")
                        if vitals_info != last_vitals_info:
                            last_vitals_info = vitals_info
                            print(vitals_info)
                        if cruise_info != last_cruise_info:
                            last_cruise_info = cruise_info
                            print(f"Cruise: {cruise_info}")
                        if coupled_info != last_coupled_info:
                            last_coupled_info = coupled_info
                            print(f"Coupled mode: {coupled_info}")
                        if gear_info != last_gear_info:
                            last_gear_info = gear_info
                            print(f"Landing gear: {gear_info}")
                        if quantum_state != last_quantum_state:
                            last_quantum_state = quantum_state
                            print(f"Quantum drive: {quantum_state}")

                        power_changed = powered is not None and (
                            powered != last_state or source != last_source
                        )
                        if power_changed:
                            last_state = powered
                            last_source = source
                            print(f"Ship power: {_status_label(powered)}  [{source}]")

                        subsystems_changed = False
                        if not subsystems_initialized and any(
                            v is not None for v in subsystems.values()
                        ):
                            subsystems_initialized = True
                            subsystems_changed = True
                            last_subsystems = dict(subsystems)
                            print(f"Subsystems: {format_subsystems(subsystems)}")
                        elif subsystems_initialized:
                            changed = [
                                f"{name} -> {_status_label(val)}"
                                for name, val in subsystems.items()
                                if val is not None and val != last_subsystems.get(name)
                            ]
                            if changed:
                                subsystems_changed = True
                                for name, val in subsystems.items():
                                    if val is not None:
                                        last_subsystems[name] = val
                                print(f"Subsystem change: {', '.join(changed)}")

                        frame_dict = None
                        now = time.monotonic()

                        if (
                            power_changed
                            or subsystems_changed
                            or (now - last_json_write >= WRITE_INTERVAL_SEC)
                        ):
                            frame_dict = MessageToDict(frame, preserving_proto_field_name=True)
                            write_latest_frame_json(frame_dict, frame_count)
                            last_json_write = now

                        if DEBUG_STREAM:
                            if frame_dict is None:
                                frame_dict = MessageToDict(frame, preserving_proto_field_name=True)
                            summary = str(frame_dict)
                            if summary != last_summary:
                                last_summary = summary
                                print(f"[frame={frame_count}] {summary}")

                        if now - last_heartbeat_print >= 5.0:
                            last_heartbeat_print = now
                            ship_label = (
                                "UNKNOWN/NO SHIP"
                                if last_state is None
                                else _status_label(last_state)
                            )
                            print(
                                f"[frames={frame_count}] Ship power: {ship_label} | "
                                f"{format_subsystems(last_subsystems)}"
                            )

            except grpc.RpcError as exc:
                lights.show({})  # amber while the stream is down
                code = exc.code().name if exc.code() else "UNKNOWN"
                print(f"Telemetry stream error ({code}); retrying in 3s...")
                time.sleep(3)
            except KeyboardInterrupt:
                raise
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if telemetry_log is not None:
            telemetry_log.close()
        lights.close()
        server.shutdown()


if __name__ == "__main__":
    main()
