# The frontend bundle is platform independent: build it once on the build
# host, even when the image targets another architecture.
FROM --platform=$BUILDPLATFORM node:26-bookworm-slim AS frontend
WORKDIR /src/frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build \
    && find dist/assets -type f \( -name '*.js' -o -name '*.css' \) \
        -exec gzip -9 -k '{}' \;

# JRE for the managed Suwayomi-Server JAR.
FROM eclipse-temurin:25-jre-jammy AS java-runtime

FROM python:3.14-slim-bookworm AS runtime
# PYTHONSAFEPATH: helper processes started with `python -m tankarr.…` import
# the installed package, never code from the working directory.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONSAFEPATH=1 \
    JAVA_HOME=/opt/java/openjdk \
    PATH=/opt/java/openjdk/bin:$PATH \
    TANKARR_HOST=0.0.0.0 \
    TANKARR_PORT=8787 \
    TANKARR_DATA_DIR=/config \
    TANKARR_LIBRARY_DIR=/library \
    TANKARR_IMPORT_DIR=/import \
    TANKARR_FRONTEND_DIR=/app/frontend/dist

# RAR and RAR5 books are read with libarchive (bsdtar): maintained in Debian
# main with security updates, unlike unrar from non-free, which is no longer
# installed. unar stays as a fallback and for lsar's structured page index.
# Tesseract gets only the models the code asks for: every value of
# OCR_LANGUAGES in tankarr/local_translation.py plus osd for script detection
# (tests/test_deploy_files.py keeps the two lists in step). tesseract-ocr-all
# would add about 580 MB of models nothing reads.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
        fontconfig \
        fonts-dejavu-core \
        git \
        libarchive-tools \
        libfreetype6 \
        libgl1 \
        poppler-utils \
        python3-venv \
        tesseract-ocr \
        tesseract-ocr-ces \
        tesseract-ocr-chi-sim \
        tesseract-ocr-chi-tra \
        tesseract-ocr-dan \
        tesseract-ocr-deu \
        tesseract-ocr-ell \
        tesseract-ocr-eng \
        tesseract-ocr-fin \
        tesseract-ocr-fra \
        tesseract-ocr-hun \
        tesseract-ocr-ind \
        tesseract-ocr-ita \
        tesseract-ocr-jpn \
        tesseract-ocr-kor \
        tesseract-ocr-nld \
        tesseract-ocr-nor \
        tesseract-ocr-osd \
        tesseract-ocr-pol \
        tesseract-ocr-por \
        tesseract-ocr-ron \
        tesseract-ocr-rus \
        tesseract-ocr-spa \
        tesseract-ocr-swe \
        tesseract-ocr-tur \
        tesseract-ocr-ukr \
        tesseract-ocr-vie \
        tini \
        unar \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 tankarr \
    && useradd --uid 1000 --gid 1000 --create-home tankarr

COPY --from=java-runtime /opt/java/openjdk /opt/java/openjdk

# Dependencies change far less often than the application: install them in
# their own layer so an update only downloads the small application layers.
WORKDIR /app
COPY pyproject.toml ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['ocr']))" \
        > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY README.md ./
COPY tankarr/ ./tankarr/
COPY contrib/mit_worker.py contrib/translate_archive.py contrib/vision_balloon.py ./contrib/
ENV TANKARR_TRANSLATION_MIT_WORKER=/app/contrib/mit_worker.py \
    TANKARR_MIT_SETUP_PYTHON=/usr/bin/python3
# The package is installed into site-packages; the source copy is never
# imported at runtime, so it is removed to keep the image small.
RUN pip install --no-cache-dir --no-deps . \
    && rm -r /app/tankarr \
    && mkdir -p /config /library /import /downloads /usenet \
    && chown tankarr:tankarr /config /library /import /downloads /usenet
COPY --from=frontend /src/frontend/dist ./frontend/dist/
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# The commit the image was built from, shown on the System page.
ARG TANKARR_COMMIT=""
ENV TANKARR_BUILD_COMMIT=$TANKARR_COMMIT
LABEL org.opencontainers.image.title="Tankarr" \
      org.opencontainers.image.description="Self-hosted manga, manhwa and comics manager for the *arr stack" \
      org.opencontainers.image.url="https://github.com/Renzodef/tankarr" \
      org.opencontainers.image.source="https://github.com/Renzodef/tankarr" \
      org.opencontainers.image.documentation="https://renzodef.github.io/tankarr/" \
      org.opencontainers.image.licenses="GPL-3.0-only"

# The entrypoint drops to the "tankarr" user (uid/gid 1000, or PUID/PGID when
# set) before starting the application, like the other *arr images; a
# container started with --user runs as that user directly. Tankarr itself
# never runs as root.
EXPOSE 8787
VOLUME ["/config", "/library"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8787/api/ready || exit 1
# The entrypoint hands PID 1 to tini (after dropping root), which reaps
# orphaned processes. Without it Tankarr is PID 1: a healthcheck `curl` that
# outlives its timed-out shell is re-parented to Tankarr, which never waits
# for it, and stays a zombie.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["tankarr"]
