# SC Telemetry

Star Citizen telemetry dashboard with Razer Huntsman Chroma keyboard lighting and keybind profile management.

## Features

- **Live dashboard** — web-based telemetry view at `http://127.0.0.1:8080/`
- **Razer Chroma keyboard lighting** — keys light up to show ship status (gear, shields, weapons, etc.)
- **Keybind profiles** — load key mappings from Star Citizen profile XML files; switch profiles from the dashboard dropdown
- **Multiple profiles** — drop custom `.xml` profiles into `profiles/` and select them in the UI

## Requirements

- Windows 10 or later
- Python 3.10+
- Razer Huntsman (or any Chroma-supported keyboard) with Razer Synapse installed
- Star Citizen with the telemetry service enabled

## Setup

### 1. Enable telemetry in Star Citizen

Add these lines to `user.cfg` in your Star Citizen installation folder:

```
server.game.telemetry.enabled = 1
server.game.telemetry.trigger.actions.enabled = 1
```

### 2. Get the telemetry passphrase

In Star Citizen: **Options > Comms** — copy the telemetry passphrase.

### 3. Install dependencies

```bash
pip install grpcio requests protobuf python-dotenv
```

### 4. Set your passphrase

Create a `.env` file in the project folder (same directory as `telemetry.py`):

```
SC_TELEMETRY_PASSPHRASE=your-passphrase-here
```

The `.env` file is gitignored, so your passphrase stays private. Alternatively, set the `SC_TELEMETRY_PASSPHRASE` environment variable directly — the script works either way, and also works without `python-dotenv` installed if you use environment variables only.

### 5. Generate telemetry stubs

The script needs gRPC stubs from the Star Citizen telemetry API. Place them in `generated/sc/game/telemetry/v1/`.

### 6. Run

```bash
python telemetry.py
```

Then open **http://127.0.0.1:8080/** in your browser.

## Keybind Profiles

Key mappings are read from XML files in the `profiles/` directory. The script maps telemetry states to the keys bound to in-game actions:

| Telemetry state | Profile action |
|---|---|
| Landing gear | `v_toggle_landing_system` |
| VTOL | `v_vtol_toggle` |
| Ship power | `v_power_toggle` |
| Shields | `v_power_toggle_shields` |
| Weapons | `v_power_toggle_weapons` |
| Engines | `v_power_toggle_thrusters` |
| Decoy | `v_weapon_countermeasure_decoy_launch` |
| Noise | `v_weapon_countermeasure_noise_launch` |
| Ship lights | `v_lights` |
| Master mode | `v_master_mode_cycle_long` |
| Coupled mode | `v_ifcs_vector_decoupling_toggle` |
| Gimbals | `v_weapon_gimbals_state_toggle` |

To use a custom profile, export your keybinds from Star Citizen and save the XML in `profiles/`. Select it from the dashboard dropdown.

## Keyboard Lighting

Keys light up with these colours:

| Colour | Meaning |
|---|---|
| Green | ON / deployed / active |
| Red | OFF / retracted / inactive |
| Amber | Unknown / no data |
| White | Movement keys (WASD, QE) |
| Blinking | In transition (gear deploying/retracting) |

Special keys:
- **Hold Left Alt** — the coupled key (C) shows speed limiter state instead
- **Hold Right Alt** — the lights key shows light amplification state instead
- **Hold F** — only the F key stays lit (dashboard focus mode)
- **Low hydration/hunger** — all keys flash to grab your attention

### Position calculator

Paste `Coordinates: x:... y:... z:...` into the dashboard's **Position Calculator** and select **Set new fix**. The dashboard displays the last actual fix, an approximate calculated position, and the correction from the previous estimate. Movement is estimated from telemetry heading, speed, and vertical speed; each new fix resets the calculated position and motion baseline so drift correction starts from that point. The X/Y integration assumes heading 0° points along +Y and 90° along +X, with Z updated from vertical speed. This is an approximation, not precise telemetry-provided positioning.

## Project structure

```
sc-telemetry/
├── telemetry.py                  # Main telemetry script (gRPC + Chroma + HTTP server)
├── Dashboard.html           # Web dashboard UI
└── profiles/
    └── defaultProfile.xml   # Default keybind profile
```

## License

This project is provided as-is for personal use with Star Citizen.
