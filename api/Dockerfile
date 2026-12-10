# Release image: the `app` package ships as ONE native extension compiled by Nuitka. No .py source of ours is in
# any layer (the deps stage never sees app/), and the last RUN fails the build if a .py file slips in.
# ffmpeg: STANAG 4609 transport streams are remuxed (stream copy, no re-encode) to MP4 so browsers can play them.
# Built with only that path (mpegts in, mp4 out, video parsers + decoders for probing): ~5 MB instead of Debian's
# 457 MB ffmpeg with every codec and X11/GPU library. Tarball pinned by SHA-256 (PGP-verified against the FFmpeg
# release signing key FCF986EA15E6E293A5644F10B4322F04D67658D8 when the pin was set).
FROM python:3.12-slim AS ffmpeg
ARG FFMPEG=7.1.6 FFMPEG_SHA256=d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f
RUN apt-get update && apt-get install -y --no-install-recommends gcc make libc6-dev xz-utils \
 && python -c "import urllib.request as u; u.urlretrieve('https://ffmpeg.org/releases/ffmpeg-$FFMPEG.tar.xz', 'f.txz')" \
 && echo "$FFMPEG_SHA256  f.txz" | sha256sum -c && tar xf f.txz && cd ffmpeg-$FFMPEG \
 && ./configure --prefix=/opt/ffmpeg --disable-everything --disable-autodetect --disable-doc --disable-network \
      --disable-ffplay --disable-ffprobe --disable-x86asm --enable-protocol=file --enable-demuxer=mpegts \
      --enable-muxer=mp4 --enable-parser=h264,hevc,mpegvideo --enable-decoder=h264,hevc,mpeg2video \
 && make -j"$(nproc)" && make install

# Rust hot loops (api/native -> `redline_native`, PyO3, stable ABI): ULog reading 2.6-3x faster than Python.
# Built with the same Python as the image; Cargo.lock pins every crate. --locked fails the build on any drift.
FROM python:3.12-slim AS native
COPY --from=rust:1-slim /usr/local/cargo /usr/local/cargo
COPY --from=rust:1-slim /usr/local/rustup /usr/local/rustup
ENV CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup PATH=/usr/local/cargo/bin:$PATH
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
WORKDIR /native
COPY native/Cargo.toml native/Cargo.lock ./
COPY native/src src
RUN cargo build --release --locked --features extension-module \
 && cp target/release/libredline_native.so /redline_native.abi3.so

FROM python:3.12-slim AS deps
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=native /redline_native.abi3.so /usr/local/lib/python3.12/site-packages/redline_native.abi3.so
WORKDIR /app
COPY pyproject.toml constraints.txt ./
RUN python -c "import tomllib;print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > req.txt \
 && pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r req.txt -c constraints.txt && rm req.txt && useradd -r app

FROM deps AS compile
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && pip install --no-cache-dir nuitka==4.4.1
COPY app app
RUN python -m nuitka --module app --include-package=app --output-dir=/out --remove-output --no-pyi-file --lto=no \
 && rm -rf app
COPY alembic.ini .
COPY migrations migrations
# migrations ship as bytecode only (alembic.ini: sourceless = true)
RUN python -m compileall -q -b migrations && find migrations -name '*.py' -delete && rm -rf migrations/__pycache__ \
    migrations/versions/__pycache__

FROM deps
COPY --from=compile /out/ /app/
COPY --from=compile /app/alembic.ini /app/alembic.ini
COPY --from=compile /app/migrations /app/migrations
RUN ls /app/app.*.so && test -z "$(find / -xdev -path /proc -prune -o \( -path '*/app/*.py' -o -path '/app/*.py' \) -print)"
ENV PYTHONPATH=/app
USER app
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${API_WORKERS:-4} --proxy-headers --forwarded-allow-ips '*' --root-path /api"]
# ^ api has no published port; only the web proxy can reach it, so trusting X-Forwarded-For is safe.
