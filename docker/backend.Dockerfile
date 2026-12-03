FROM python:3.11-slim-bookworm

ARG PYTORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ARG SETUPTOOLS_REQUIREMENT=setuptools>=84.1,<86
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 lpr \
    && useradd --uid 10001 --gid 10001 --create-home lpr \
    && install -d -o lpr -g lpr -m 0700 /data/results /data/uploads /data/camera-configs /data/Map /data/huggingface /app/model/ocr-base \
    && install -d -o lpr -g lpr -m 0755 /run/lpr

COPY backend/requirements*.txt ./backend/
RUN python -m pip install --index-url "$PYTORCH_INDEX_URL" 'torch>=2.6,<3' 'torchvision>=0.21,<1' \
    && python -m pip install "$SETUPTOOLS_REQUIREMENT" -r backend/requirements.txt \
    && python -m pip check

COPY backend/ ./backend/
COPY model/weights/detector.pt ./model/weights/detector.pt
COPY model/classify/classify.pt model/classify/class_map.json ./model/classify/
COPY --chown=lpr:lpr model/ocr/ ./model/ocr/

USER lpr
CMD ["python", "-m", "uvicorn", "backend.app:app", "--uds", "/run/lpr/api.sock", "--no-proxy-headers", "--no-access-log"]
