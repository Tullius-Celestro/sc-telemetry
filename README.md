# SC Telemetry

Star Citizen telemetry dashboard with Razer Chroma keyboard lighting and keybind profile management.

## Features

- **Live dashboard** — web-based telemetry view at `http://127.0.0.1:8080/`
- **Razer Chroma keyboard lighting** — keys light up to show ship status (gear, shields, weapons, etc.)
- **Keybind profiles** — load key mappings from Star Citizen profile XML files; switch profiles from the dashboard dropdown
- **Multiple profiles** — drop custom `.xml` profiles into `profiles/` and select them in the UI

## Requirements

- Windows 10 or later (for Razer Chroma keyboard lighting)
- Python 3.10+
- Razer Synapse with Chroma SDK installed (for keyboard lighting)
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
pip install grpcio requests protobuf
```

### 4. Generate telemetry stubs

The script needs gRPC stubs from the Star Citizen telemetry API. Place them in `generated/sc/game/telemetry/v1/`.

### 5. Run

```bash
# Set the passphrase as an environment variable
# Windows PowerShell:
$env:SC_TELEMETRY_PASSPHRASE = "your-passphrase-here"

# Windows CMD:
set SC_TELEMETRY_PASSPHRASE=your-passphrase-here

# Linux/macOS:
export SC_TELEMETRY_PASSPHRASE="your-passphrase-here"

python Test.py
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

## Alternative: StarDeck Stream Deck Plugin

If you have an Elgato Stream Deck, the [StarDeck plugin](https://github.com/cig-oss/sc-stardeck-plugin) by Cloud Imperium Games provides a native Stream Deck integration with the same telemetry data.

### StarDeck installation

1. Download from the [Elgato Marketplace](https://www.elgato.com/marketplace) or build from source
2. Install the Stream Deck app (7.1 or later)
3. Enable telemetry in Star Citizen (same `user.cfg` lines above)
4. Enter the telemetry passphrase in **Global Plugin Settings** on any StarDeck key

StarDeck keys show live values (speed, altitude, fuel, shields) and can send actions back to the game. It runs as a native Rust application with no server or account required.

## Project structure

```
sc-telemetry/
├── Test.py                  # Main telemetry script (gRPC + Chroma + HTTP server)
├── Dashboard.html           # Web dashboard UI
└── profiles/
    └── defaultProfile.xml   # Default keybind profile
```

## License

This project is provided as-is for personal use with Star Citizen.
