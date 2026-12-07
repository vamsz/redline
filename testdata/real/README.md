# Real data only

Everything REDline is tested and demoed with is a genuine recording from public sources. Nothing is synthetic.
Fetch / verify: `python testdata/fetch_real.py` (SHA-256 pinned in `SHA256SUMS`).

| File | What it is | Source / license |
|---|---|---|
| `sample.ulg` | AUAV-X2.1 PX4 log, 3 min bench handling, 288 signals, logged errors | PX4/pyulog test data, BSD-3 |
| `sample_appended_multiple.ulg` | Pixhawk 4 Pro PX4 log with appended data sections | PX4/pyulog test data, BSD-3 |
| `px4_v6x_hexa_flight.ulg` | 93 s hexarotor flight to 20 m, Pixhawk 6X, PX4 v1.17, 2,944 signals | public log on review.px4.io |
| `ardusub_bench.tlog` | ArduSub (BlueROV-class UUV) MAVLink telemetry on the bench, 220 signals | mavlink/rust-mavlink test data, MIT/Apache-2.0 |
| `kenworth_t660_drive.log` | J1939 bus, 2015 Kenworth T660 (PACCAR MX-13), 411 s yard drive with hard ABS stops | Colorado State University heavy-vehicle CAN data |
| `j1939_demo.dbc` | SAE J1939 DBC: EEC1 engine speed, CCVS1 wheel speed (matched by PGN) | CSS-Electronics/api-examples, MIT |
| `px4_review_search.json` | real PX4 Flight Review search response ("hexarotor") | review.px4.io |
| `mattermost_api.json` | real Mattermost 10 API responses: REDline run alerts for 3 real flight logs, read back by the Mattermost source | own server, `deploy/integrations/mattermost_source.py` |
| `jira_api.json` | real Jira Data Center 9.12 API responses: issues filed from REDline's findings on real flight logs, read back by the Jira source | own server, `deploy/integrations/atlassian_source.py` |
| `confluence_api.json` | real Confluence Data Center 8.5 API responses: test report pages for real flight logs + REDline's roadmap, read back by the Confluence source | own server, `deploy/integrations/atlassian_source.py` |
| `gitlab_api.json` | real GitLab CE 17.5 API responses: REDline's own git history, an MR, issues filed from REDline's findings on real flight logs | own server, `deploy/integrations/gitlab_source.py` |
| `sample_imu.csv` | `sensor_combined` of `sample.ulg` as CSV (ulog2csv layout) | derived from `sample.ulg` |
| `sample_sensor_combined_0.csv` | pyulog `ulog2csv` output of `sample.ulg`, untouched (`timestamp` = boot µs) | derived from `sample.ulg` |
| `kenworth_t660_60s.blf` | first 60 s of the Kenworth capture in Vector BLF | derived from `kenworth_t660_drive.log` |

| `seabird_sta0860.cnv` | Sea-Bird CTD cast from R/V "Dr. Fridtjof Nansen" (25°27.85'S 44°15.34'E) | castelao/seabird, BSD-3 |
| `seabird_dpirx003.cnv` | Sea-Bird CTD cast with elapsed seconds, temp, conductivity, salinity | castelao/seabird, BSD-3 |
| `sonar_rtsys_001.xtf` | first 500 pings of RTSYS 455 kHz dual-channel side-scan sonar (Delaware Bay) | OverlordFlowers/XTF_Reader |
| `n2k_susteranna2020.n2k` | real NMEA 2000 capture aboard S/Y Suster Anna (heading, attitude, speed, depth, GNSS, wind, env) | canboat/canboat, GPL-3 |
| `n2k_canboat_json.json` | real canboat analyzer JSON lines output (GNSS 129029, ROT 127251, engine, AIS) | canboat/canboat, GPL-3 |
| `opssat_ad_segments.csv` | real telemetry from ESA's OPS-SAT satellite in orbit: 9 channels, 2,123 labelled segments, long format (`channel,timestamp,value`); Zenodo record 15108715 | KP Labs / ESA, CC BY 4.0 |
| `ardupilot_plane_20170710.bin` | real ArduPlane 3.7.1 DataFlash log, first 12 MB of the 13-18-22 flight (ground, take-off, climb), Euboea Greece; byte-exact prefix | UnATRaP, NTUA, CC BY 4.0, doi 10.17632/yhyfnvp2vd.1 |
| `ardupilot_plane_20170710.param` | parameters of that flight | same |
| `ardupilot_plane_20170710.tlog` | real ArduPlane MAVLink tlog of the 13-10-41 flight (same day, same aircraft) | same |
| `iss_nasa_jsc.oem` | real ISS ephemeris issued 2026-12-02 by NASA JSC FOD/TOPO, CCSDS OEM 2.0 KVN, EME2000, 4-min steps for 15 days | NASA public data (nasa-public-data S3, ISS_OEM) |
| `celestrak_stations.tle` | real NORAD two-line element sets for 12 crewed / station objects (ISS modules, CSS, Progress, Tianzhou...), epoch 2026-12-04 | CelesTrak GP data |
| `signalk_deltas.jsonl` | the TCP delta stream (port 8375, `context:"*"` subscription) of the real Signal K server 2.38.0 fed `nmea_furuno_gnss`, `nmea_hemisphere_compass` and `nmea_sounder_dbt` over its UDP NMEA input; arrival times 2026-12-04 | derived from those captures |
| `uavfd_fault_m4_10.mat` | real hexarotor flight (CubeBlack, ArduCopter 4.4-dev) with a 10 % chipped blade on motor 4, Ancona 2022-10-14, Mission Planner DataFlash->MATLAB export (3 IMUs at ~376 Hz, 6 ESC RPMs, fault label) | UAV-FD, Univ. Politecnica delle Marche, Zenodo 7648996, CC BY 4.0 |
| `uavfd_features.npz` | derived: `learned.features` (per-second mean / spread / rate + 8 spectrum bands of >= 100 Hz channels) of the 6 healthy flights NO_FAULT1-6 the 10 % chipped-blade flights FAULT_M2_10 / M5_10 / M6_10 and the 5 % FAULT_M6_5 of the same hexarotor; raw flights (380 MB) SHA-pinned in `fetch_real.py`, not kept | UAV-FD, Zenodo 7648996, CC BY 4.0 |
| `adsb_pymodes_delft.csv` | 2,000 real recorded Mode S / ADS-B messages (epoch s, hex), easyJet EZY85MH (406B90) over Germany/Netherlands, 2016-03-14 | TU Delft, pyModeS test data, GPL-3 |
| `adsb_readsb_delft.sbs` | SBS/BaseStation output of the real readsb decoder (wiedehopf/readsb `5a43f40`) fed those messages on its raw port at 10x (`deploy/integrations/readsb_feed.py --capture`); arrival times are the capture's own (2026-12-04) | derived from the above |
| `ardupilot_vtol_pinpoint_f01.bin` | real ArduPlane 4.6.2 DataFlash log (Matek H743 VTOL, 2 IMUs, 2 EKF3 cores, FMTU units), Spain 2026-07-05; first 4 MiB of `flight01/test_flight01.BIN` inflated from the Zenodo zip | PinPoint / LeftCape, Zenodo 23214783, CC BY 4.0 |
| `ni_pci6133_daqmx.tdms` | real NI PCI-6133 capture through a BNC-2110: Dev1/ai0 (~5 V) and Dev1/ai1 (~1 V), 10 kS/s, 303,104 samples each, NI-DAQmx TDMS logging (DAQmx raw int16 + NI linear scale), 2024-03-12 | juliancabaleiro/nidaqmx-python-examples, MIT |

Derived files are format conversions of the real recordings; no values are invented.
Have recordings from your own vehicles, rigs or ranges? Add them here and to `SHA256SUMS`.
