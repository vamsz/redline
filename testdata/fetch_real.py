"""Download the real-world recordings REDline is tested and demoed with into testdata/real/ (never synthetic data).

    python testdata/fetch_real.py

Every file is pinned by SHA-256 (SHA256SUMS); a mismatch refuses to continue.

Sources (all public):
  sample*.ulg               genuine PX4 hardware logs (AUAV-X2.1, Pixhawk 4 Pro), PX4/pyulog test data (BSD-3)
  px4_v6x_hexa_flight.ulg   genuine 93 s hexarotor flight, Pixhawk 6X (PX4 v1.17), public on PX4 Flight Review
  ardusub_bench.tlog        genuine ArduSub (BlueROV-class UUV) MAVLink telemetry on the bench, mavlink/rust-mavlink
                            test data (MIT/Apache-2.0)
  kenworth_t660_drive.log   genuine J1939 bus capture, 2015 Kenworth T660 (PACCAR MX-13) driven with hard-braking
                            manoeuvres; Colorado State University heavy-vehicle CAN data (Prof. J. Daily)
  j1939_demo.dbc            SAE J1939 demo DBC (EEC1 engine speed, CCVS1 wheel speed),
                            CSS-Electronics/api-examples (MIT)
  px4_review_search.json    a real PX4 Flight Review search response ("hexarotor", 10 newest public flights),
                            captured once so the connector's parser is tested against the live format
  opensky_bengaluru.json    a real OpenSky Network ADS-B state snapshot over Bengaluru (HAL + BLR airports)
  nmea_*.nmea               real marine/GNSS receiver captures from the gpsd project test suite (BSD-2): depth
                            sounder (DBT), Humminbird fishfinder (DPT/MTW/RMC), Hemisphere GPS compass (HDT),
                            Furuno GNSS, pypilot sailboat autopilot (XDR/HDM; no timestamps)
  ais_gpsd_sample.aivdm     real AIS sentences (Kurt Schwehr, AISHub, ...) with decoded values checked by two
                            independent decoders (gpsd project, BSD-2): the AIS decoder's test oracle
  karma_drone.mp4           real GoPro Hero 5 video flown on a GoPro Karma drone, with the camera's embedded GPMF
                            telemetry (accelerometer, gyro); gopro/gpmf-parser samples (Apache-2.0)
  gopro_hero6_gps.mp4       real GoPro Hero 6 video with GPMF telemetry incl. a moving GPS track (Carlsbad, CA),
                            gopro/gpmf-parser samples (Apache-2.0)
  hanaro_knsb_250220_*.csv  raw DAQ exports of a real KNSB solid rocket motor static fire (Seoul National University
                            HANARO team, 2025-02-20; snu-hanaro/static-fire-toolkit, MIT): headerless transposed
                            load-cell log (row 1 time s, row 2 amplifier V, ~100 Hz) + ';' pressure logger (bar, 10 Hz)
  hanaro_knsb_250220_*_result.csv  the HANARO team's own processed output of that firing (their toolkit): an
                            independent oracle for our impulse / peak-pressure numbers
  tmt_aerotech_i284w_199*.eng two real Tripoli Motor Testing static-fire thrust curves of the same AeroTech I284W motor
                            (1997, 1999), RASP format via ThrustCurve.org: motor-to-motor comparison
  ch10_kc135_d200_opscheck.c10  real IRIG 106 Chapter 10 recording: KC-135 ops check on a Heim D200 recorder (2011),
                            MIL-STD-1553 + ARINC 429 (air data / inertial) + video; atac/pychapter10 test data (BSD-3)
  ch10_heim_gss100.c10      real Chapter 10 recording from a Heim GSS-100 (2009): 1553, ARINC 429, analog, PCM
  stanag4609_day_flight.ts   first 30,000 TS packets (5.6 MB) of the real "Day Flight.mpg" UAS clip (EON sensor,
                            2009, H.264 + asynchronous MISB ST 0601 KLV), FFmpeg samples archive; fetched with an HTTP
                            Range, never re-encoded. Includes its first checksum-valid local set (tag 22 is 4 bytes)
  ais_digitraffic_baltic.json a real live AIS snapshot of vessels in Finnish/Baltic waters (Fintraffic Digitraffic,
                            CC BY 4.0)
  seabird_sta0860.cnv       real Sea-Bird SBE 911plus CTD cast from R/V "Dr. Fridtjof Nansen" (2008-08-28, SW Indian
                            Ocean, 25°27.85'S 44°15.34'E), castelao/seabird sample data (BSD-3)
  seabird_dpirx003.cnv      real Sea-Bird CTD cast with elapsed time, dual temperature/conductivity, salinity (2008-04-02),
                            castelao/seabird sample data (BSD-3)
  sonar_rtsys_001.xtf       first 500 pings (1,217,024 B) of a real RTSYS 455 kHz dual-channel side-scan sonar survey
                            (Delaware Bay, 2024-08-07), OverlordFlowers/XTF_Reader test data; fetched with HTTP Range
  n2k_susteranna2020.n2k    real NMEA 2000 Actisense capture aboard S/Y Suster Anna (2020-08-22: heading, ROT, attitude,
                            speed, water depth, GNSS, wind, environment), canboat/canboat samples (GPL-3)
  n2k_canboat_json.json     real canboat analyzer JSON output covering GNSS PGN 129029, ROT 127251, engine & AIS,
                            canboat/canboat analyzer tests (GPL-3)
Derived only from the real files above (format conversions, no values invented):
  sample_imu.csv            sensor_combined of sample.ulg as CSV (what pyulog's ulog2csv produces)
  sample_sensor_combined_0.csv  pyulog ulog2csv output of sample.ulg, untouched (timestamp in µs)
  kenworth_t660_60s.blf     first 60 s of the real Kenworth capture in Vector BLF
  nuway_shuttle_120s.{mcap,db3}  first 120 s of a real ROS 2 bag from the nUWAy2 autonomous shuttle bus (2024-09-03,
                            SBG INS: sensor_msgs/Imu, NavSatFix, nav_msgs/Odometry, custom sbg_driver messages),
                            xrkong/nuway_rosbag on Hugging Face (MIT); messages copied byte-for-byte into ROS 2 MCAP
                            and SQLite3 storage so both bag formats are tested
"""

import csv
import gzip
import hashlib
import io
import pathlib
import struct
import sys
import urllib.request
import zipfile
import zlib

OUT = pathlib.Path(__file__).parent / "real"
PINS = OUT / "SHA256SUMS"
PYULOG = "https://raw.githubusercontent.com/PX4/pyulog/main/test/"
SOURCES = {
    "sample.ulg": PYULOG + "sample.ulg",
    "sample_appended_multiple.ulg": PYULOG + "sample_appended_multiple.ulg",
    "px4_v6x_hexa_flight.ulg": "https://review.px4.io/download?log=68e04c81-0be3-45aa-b0d9-c6a2fa3b5374",
    "ardusub_bench.tlog": "https://raw.githubusercontent.com/mavlink/rust-mavlink/master/mavlink/tests/log.tlog",
    "kenworth_t660_drive.log": "https://www.engr.colostate.edu/~jdaily/J1939/files/candump_kw_drive.zip",
    "j1939_demo.dbc": "https://raw.githubusercontent.com/CSS-Electronics/api-examples/master/examples/"
                      "data-processing/dbc_files/CSS-Electronics-SAE-J1939-DEMO.dbc",
    "px4_review_search.json": "https://review.px4.io/browse_data_retrieval?draw=1&start=0&length=10"
                              "&order%5B0%5D%5Bcolumn%5D=1&order%5B0%5D%5Bdir%5D=desc&search%5Bvalue%5D=hexarotor",
    "nmea_sounder_dbt.nmea": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/daemon/sounder.log",
    "nmea_humminbird_m37.nmea": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/daemon/humminbird-M37.log",
    "nmea_hemisphere_compass.nmea": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/daemon/hemi.log",
    "nmea_furuno_gnss.nmea": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/daemon/furuno_gl_ga.log",
    "nmea_pypilot.nmea": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/daemon/pypilot.log",
    "ais_gpsd_sample.aivdm": "https://gitlab.com/gpsd/gpsd/-/raw/master/test/sample.aivdm",
    "karma_drone.mp4": "https://raw.githubusercontent.com/gopro/gpmf-parser/main/samples/karma.mp4",
    "gopro_hero6_gps.mp4": "https://raw.githubusercontent.com/gopro/gpmf-parser/main/samples/hero6.mp4",
    "hanaro_knsb_250220_thrust_raw.csv": "https://raw.githubusercontent.com/snu-hanaro/static-fire-toolkit/"
                                         "main/examples/data/_thrust_raw/KNSB_250220_thrust_raw.csv",
    "hanaro_knsb_250220_pressure_raw.csv": "https://raw.githubusercontent.com/snu-hanaro/static-fire-toolkit/"
                                           "main/examples/data/_pressure_raw/KNSB_250220_pressure_raw.csv",
    "hanaro_knsb_250220_thrust_result.csv": "https://raw.githubusercontent.com/snu-hanaro/static-fire-toolkit/"
                                            "main/examples/results/thrust/KNSB_250220_thrust.csv",
    "hanaro_knsb_250220_pressure_result.csv": "https://raw.githubusercontent.com/snu-hanaro/static-fire-toolkit/"
                                              "main/examples/results/pressure/KNSB_250220_pressure.csv",
    "tmt_aerotech_i284w_1997.eng": ("thrustcurve", "5f4294d200023100000000c5", "5f4294d20002e90000000039"),
    "tmt_aerotech_i284w_1999.eng": ("thrustcurve", "5f4294d200023100000000c5", "5f4294d20002e9000000003b"),
    "ch10_kc135_d200_opscheck.c10": "https://raw.githubusercontent.com/atac/pychapter10/master/tests/sample.c10",
    "ch10_heim_gss100.c10": "https://raw.githubusercontent.com/atac/pychapter10/master/tests/pcm.c10",
    "stanag4609_day_flight.ts": ("range", "https://samples.ffmpeg.org/MPEG2/mpegts-klv/Day%20Flight.mpg", 30_000 * 188),
    "ais_digitraffic_baltic.json": "https://meri.digitraffic.fi/api/ais/v1/locations",
    "opensky_bengaluru.json": "https://opensky-network.org/api/states/all?lamin=12.8&lomin=77.4&lamax=13.4&lomax=78.0",
    "seabird_sta0860.cnv": "https://raw.githubusercontent.com/castelao/seabird/master/sampledata/CTD/sta0860.cnv",
    "seabird_dpirx003.cnv": "https://raw.githubusercontent.com/castelao/seabird/master/sampledata/CTD/dPIRX003.cnv",
    "sonar_rtsys_001.xtf": ("range",
                            "https://raw.githubusercontent.com/OverlordFlowers/XTF_Reader/main/test_xtf/20240807_143421_RTSYS_001.xtf",
                            1_217_024),
    "n2k_susteranna2020.n2k": "https://raw.githubusercontent.com/canboat/canboat/master/samples/susteranna2020.raw",
    "opssat_ad_segments.csv": "https://zenodo.org/api/records/15108715/files/segments.csv/content",
    # UnATRaP, NTUA: three real ArduPlane 3.7.1 flights (Greece, 2017-07-10), CC BY 4.0, doi 10.17632/yhyfnvp2vd.1.
    # The DataFlash log is the first 12 MB of the 13-18-22 flight (ground, take-off, climb): a byte-exact prefix.
    "ardupilot_plane_20170710.bin": ("range", "https://data.mendeley.com/public-files/datasets/yhyfnvp2vd/files/fd42c326-8a9a-421d-8dc7-51a7624173e9/file_downloaded", 12_000_000),
    "ardupilot_plane_20170710.param": "https://data.mendeley.com/public-files/datasets/yhyfnvp2vd/files/854d015a-ada4-4c9f-8d9e-2065b5487ea7/file_downloaded",
    "ardupilot_plane_20170710.tlog": "https://data.mendeley.com/public-files/datasets/yhyfnvp2vd/files/034a9990-9ae8-48e7-8df6-be48ada65c94/file_downloaded",
    "n2k_canboat_json.json": "https://raw.githubusercontent.com/canboat/canboat/master/analyzer/tests/pgn-test-json.out",
    # Space. NASA JSC/FOD/TOPO ISS ephemeris, CCSDS OEM 2.0 (EME2000, UTC), public; republished as "current": the
    # 2026-12-02 issue is pinned. CelesTrak space-station TLEs (NORAD GP data), snapshot of 2026-12-04.
    "iss_nasa_jsc.oem": "https://nasa-public-data.s3.amazonaws.com/iss-coords/current/ISS_OEM/ISS.OEM_J2K_EPH.txt",
    "celestrak_stations.tle": "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=tle",
    # UAV-FD (Univ. Politecnica delle Marche), Zenodo 7648996, CC BY 4.0: real hexarotor, 10 % chipped blade on motor 4,
    # ArduCopter 4.4, Mission Planner .mat export (published md5 76cde4e92881f3ec0f02d2af40a516c9)
    "uavfd_fault_m4_10.mat": "https://zenodo.org/api/records/7648996/files/FAULT_M4_10.mat/content",
    # Real recorded Mode S / ADS-B messages (TU Delft receiver, 2016-03-14), pyModeS test data (GPL-3)
    "adsb_pymodes_delft.csv": "https://raw.githubusercontent.com/junzis/pyModeS/master/tests/data/sample_data_adsb.csv",
    # PinPoint (LeftCape), Zenodo 23214783, CC BY 4.0: real ArduPlane 4.6.2 VTOL flight (Spain, 2026-07-05), two IMUs and
    # two EKF3 cores, FMTU units. First 4 MiB of flight01/test_flight01.BIN (full file sha c78b5c5b…, as published).
    # Real NI PCI-6133 capture (2 AI channels, 10 kS/s, NI-DAQmx TDMS logging, DAQmx raw int16 + linear scale),
    # 2024-03-12, from juliancabaleiro/nidaqmx-python-examples (MIT), served by GitHub LFS.
    "ni_pci6133_daqmx.tdms": "https://media.githubusercontent.com/media/juliancabaleiro/nidaqmx-python-examples/main/examples/TDMS/data.tdms",
    "ardupilot_vtol_pinpoint_f01.bin": ("zipprefix", "https://zenodo.org/api/records/23214783/files/flight01.zip/content",
                                        "flight01/test_flight01.BIN", 4 << 20),
}


def thrustcurve(motor_id: str, simfile_id: str) -> bytes:
    """ThrustCurve.org's public API (direct file links refuse scripts): one data file of a motor, as uploaded."""
    import base64
    import json

    req = urllib.request.Request("https://www.thrustcurve.org/api/v1/download.json", method="POST",
                                 data=json.dumps({"motorIds": [motor_id], "data": "file"}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "REDline-testdata"})
    with urllib.request.urlopen(req, timeout=60) as r:
        files = json.load(r)["results"]
    return base64.b64decode(next(f["data"] for f in files if f["simfileId"] == simfile_id))


def download(name: str, url, dest: pathlib.Path):
    print("downloading", name, flush=True)
    if isinstance(url, tuple) and url[0] == "range":  # a byte prefix of a large public file (TS cuts cleanly)
        req = urllib.request.Request(url[1], headers={"User-Agent": "REDline-testdata", "Range": f"bytes=0-{url[2] - 1}"})
        with urllib.request.urlopen(req, timeout=600) as r:
            dest.write_bytes(r.read())
        return
    if isinstance(url, tuple) and url[0] == "zipprefix":  # first n bytes of one entry inside a large public zip
        _, zurl, entry, n = url
        req = urllib.request.Request(zurl, headers={"User-Agent": "REDline-testdata", "Range": f"bytes=0-{n * 2}"})
        with urllib.request.urlopen(req, timeout=600) as r:
            b = r.read()
        i = 0
        while b[i:i + 4] == b"PK\x03\x04":  # walk local headers (sizes are in them: no data descriptors here)
            _, _, _, meth, _, _, _, csize, _, nlen, elen = struct.unpack("<IHHHHHIIIHH", b[i:i + 30])
            start = i + 30 + nlen + elen
            if b[i + 30:i + 30 + nlen].decode() == entry:
                data = b[start:start + csize]
                dest.write_bytes(zlib.decompressobj(-15).decompress(data, n) if meth == 8 else data[:n])
                return
            i = start + csize
        raise RuntimeError(f"{entry} not in the first {n * 2} bytes of {zurl}")
    if isinstance(url, tuple):  # API source
        dest.write_bytes(thrustcurve(*url[1:]))
        return
    req = urllib.request.Request(url, headers={"User-Agent": "REDline-testdata", "Digitraffic-User": "REDline-testdata",
                                               "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=180) as r:
        body = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            body = z.read(next(n for n in z.namelist() if not n.endswith("/")))
    dest.write_bytes(body)


def derive_csv(dest: pathlib.Path):
    from pyulog import ULog

    d = ULog(str(OUT / "sample.ulg"), ["sensor_combined"]).data_list[0].data
    cols = [("accelerometer_m_s2[0]", "accel_x [m/s²]"), ("accelerometer_m_s2[1]", "accel_y [m/s²]"),
            ("accelerometer_m_s2[2]", "accel_z [m/s²]"), ("gyro_rad[0]", "gyro_x [rad/s]"),
            ("gyro_rad[1]", "gyro_y [rad/s]"), ("gyro_rad[2]", "gyro_z [rad/s]")]
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_s"] + [h for _, h in cols])
        for i in range(len(d["timestamp"])):
            w.writerow([f"{d['timestamp'][i] / 1e6:.6f}"] + [repr(float(d[k][i])) for k, _ in cols])


def derive_ulog2csv(dest: pathlib.Path):
    """pyulog's own ulog2csv output, untouched: first column `timestamp` in boot µs."""
    import shutil
    import tempfile

    from pyulog.ulog2csv import convert_ulog2csv

    with tempfile.TemporaryDirectory() as d:
        convert_ulog2csv(str(OUT / "sample.ulg"), "sensor_combined", d, ",", None, None)
        shutil.copy(next(pathlib.Path(d).glob("*.csv")), dest)


UAVFD = "https://zenodo.org/api/records/7648996/files/{}.mat/content"
UAVFD_HEALTHY = {"NO_FAULT1": "8fa683680232dae902d7c906853fb80f5b89ffb6b43ff8e97b708bd8f8473ba5",
                 "NO_FAULT2": "58846d7e0addcb6100e7efd5ea80ad40dc18f3cfd8a8ac047547b933d1c69ec7",
                 "NO_FAULT3": "2de0f92a49e660d03d81c7a1821ec7524a500d7c77e6dba229f846fa8e375a1b",
                 "NO_FAULT4": "2a41050325fb9315cd2fd12429a31d3d7b1b2fef2a4802dada2eaea57ea3fcd3",
                 "NO_FAULT5": "85349d743ae4ea17aeb8bb4ac3c74fbe4c3f33ab8dc21b5ae29464e398c14cc2",
                 "NO_FAULT6": "fe5d6f3f02fc8a99a076ba5d251f7f341c7ff7c5759bc42283c971b9aff52cab"}
UAVFD_FAULTY = {"FAULT_M2_10": "45d7889c69fee7349f11c64f4812db33a812db3ad659f6e2d8b3501b71186fa3",
                "FAULT_M5_10": "503844932d09b0ab8c243e6b986c2f979271843af3de7709f15a172f09a45d53",
                "FAULT_M6_10": "46d864100721167bf095c291d4319e96b1ff5b9c43d4c65ca0a9ae116a393bd4",
                "FAULT_M6_5": "b636564c0bee711efdc60f570ff5859ad890655ba3e7379a1c6cd7472e9a1602"}


def derive_uavfd_features(dest: pathlib.Path):
    """learned.features of the 6 healthy + 4 chipped-blade UAV-FD flights of one hexarotor (raw: 380 MB, not kept).
    UAVFD_DIR=<folder with NO_FAULT*.mat> skips the download."""
    import io
    import os
    import tempfile

    import numpy as np

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "api"))
    from app import learned, parsers

    out = {}
    with tempfile.TemporaryDirectory() as d:
        for name, sha in {**UAVFD_HEALTHY, **UAVFD_FAULTY}.items():
            src = pathlib.Path(os.environ.get("UAVFD_DIR", d)) / f"{name}.mat"
            if not src.exists():
                download(f"UAV-FD {name}", UAVFD.format(name), src)
            if hashlib.sha256(src.read_bytes()).hexdigest() != sha:
                sys.exit(f"UAV-FD {name}: SHA-256 mismatch")
            acc: dict = {}
            for c in parsers.parse(str(src), "mat"):
                acc.setdefault(c.name, []).append((c.t_ns, c.v))
            series = {}
            for n, parts in acc.items():
                t, v = np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])
                o = np.argsort(t, kind="stable")
                series[n] = (t[o], v[o])
            t0 = min(int(t[0]) for t, _ in series.values() if len(t))
            cols, X = learned.features(series, t0)
            out[f"{name}.cols"], out[f"{name}.X"] = np.array(cols), X
    b = io.BytesIO()
    np.savez_compressed(b, **out)
    dest.write_bytes(b.getvalue())


def derive_blf(dest: pathlib.Path):
    import can

    with can.LogReader(str(OUT / "kenworth_t660_drive.log")) as src, can.BLFWriter(str(dest)) as out:
        t0 = None
        for m in src:
            t0 = m.timestamp if t0 is None else t0
            if m.timestamp - t0 > 60:
                break
            out.on_message_received(m)


NUWAY = ("https://huggingface.co/datasets/xrkong/nuway_rosbag/resolve/main/rosbag2_2024_09_03-10_05_53_waypoints/"
         "rosbag2_2024_09_03-10_05_53_0.mcap", "d2036cd12a4d80b895087e5c2efe549acfd946cd3915d0f5bf93bbc1e626cd93")


def derive_rosbag(dest: pathlib.Path):
    """First 120 s of the real 72 MB nUWAy2 shuttle bag, every message's CDR bytes copied untouched."""
    import shutil
    import tempfile

    from rosbags.highlevel import AnyReader
    from rosbags.rosbag2 import StoragePlugin, Writer

    with tempfile.TemporaryDirectory() as d:
        src = pathlib.Path(d) / "src.mcap"
        download("nUWAy2 waypoints bag (72 MB)", NUWAY[0], src)
        if hashlib.sha256(src.read_bytes()).hexdigest() != NUWAY[1]:
            sys.exit("nUWAy2 bag: SHA-256 mismatch")
        plugin = StoragePlugin.MCAP if dest.suffix == ".mcap" else StoragePlugin.SQLITE3
        out = pathlib.Path(d) / "out"
        with AnyReader([src]) as r, Writer(out, version=9, storage_plugin=plugin) as w:
            # the bag's own schemas (incl. custom sbg_driver types) → typestore → definitions + hashes in the copy
            conns = {c.id: w.add_connection(c.topic, c.msgtype, typestore=r.typestore) for c in r.connections}
            for c, t, raw in r.messages(stop=r.start_time + 120 * 10**9):
                w.write(conns[c.id], t, raw)
        shutil.copy(next(out.glob(f"*{dest.suffix}")), dest)


DERIVED = {"sample_imu.csv": derive_csv, "uavfd_features.npz": derive_uavfd_features, "sample_sensor_combined_0.csv": derive_ulog2csv,"kenworth_t660_60s.blf": derive_blf,
           "nuway_shuttle_120s.mcap": derive_rosbag, "nuway_shuttle_120s.db3": derive_rosbag}


def main():
    OUT.mkdir(exist_ok=True)
    pins = dict(line.split()[::-1] for line in PINS.read_text().splitlines() if line.strip()) if PINS.exists() else {}
    for name in [*SOURCES, *DERIVED]:
        dest = OUT / name
        if not dest.exists():
            download(name, SOURCES[name], dest) if name in SOURCES else DERIVED[name](dest)
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if name in SOURCES and name in pins and pins[name] != digest:  # a capture is pinned once taken
            sys.exit(f"{name}: SHA-256 mismatch ({digest} != pinned {pins[name]}); delete it and re-run")
        pins[name] = digest  # derived files: BLF writer embeds a timestamp, so their hash is recorded, not enforced
        print(f"  {digest[:16]}…  {dest.stat().st_size / 1e6:6.2f} MB  {name}")
    PINS.write_text("".join(f"{h}  {n}\n" for n, h in sorted(pins.items())))


if __name__ == "__main__":
    main()
