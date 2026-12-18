# Third-Party Notices

- **Jaime foundation code**: MIT License, Copyright (c) 2026 ysk424. See `LICENSE`.
- **vendor/simconnect-py313**: Derived from [patricksurry/pysimconnect](https://github.com/patricksurry/pysimconnect) (MIT License; see `vendor/simconnect-py313/LICENSE`), updated for Python 3.13, `importlib.resources` / `pathlib`, strict `ctypes` handling, and flexible MSFS 2024 `SimConnect.dll` resolution.
- **Microsoft Flight Simulator 2024 SDK (`SimConnect.dll`)**: Proprietary software provided by Microsoft Corporation under the MSFS SDK License Agreement. `SimConnect.dll` is **not** distributed in this repository; users supply their own 64-bit copy from the MSFS 2024 SDK via `SIMCONNECT_DLL_PATH` or standard SDK installation paths.
- **OurAirports data (`airports.csv`)**: Public Domain data provided by OurAirports (`https://ourairports.com/data/`). Downloaded on demand at runtime into the user's local cache and not redistributed in this repository.
