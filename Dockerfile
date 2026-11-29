# Backend image for the t3.small EC2 instance (FastAPI, Chroma, embeddings).
#
# Torch is the CPU wheel. The default PyPI wheel is the CUDA build, which is
# about 2 GB and cannot load on a 1–2 GiB instance. CPU torch is installed
# first, and the build fails if a CUDA build replaced it.
#
# One uvicorn worker. A second worker would load the embedding model again.
# Student code does not run as this user. The image's setuid helper
# (codelens-sandbox, mode 4750 root:codelens) chroots into /opt/codelens-jail
# and switches to uid 10002. Do not start this container with
# no-new-privileges: that disables the helper, and the API then refuses to
# run code. This is not a privileged container and it does not need extra
# capabilities.

FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    HF_HOME=/cache/huggingface \
    HUGGINGFACE_HUB_CACHE=/cache/huggingface \
    SENTENCE_TRANSFORMERS_HOME=/cache/huggingface \
    TRANSFORMERS_CACHE=/cache/huggingface \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2 \
    CUDA_VISIBLE_DEVICES="" \
    CODELENS_KB=/data/chroma \
    CODELENS_LOW_MEMORY=1 \
    WEB_CONCURRENCY=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-prod.txt .
RUN pip install --upgrade pip \
    && pip install torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r requirements-prod.txt \
    && python -c "import torch; assert torch.version.cuda is None, 'CUDA torch wheel slipped in: ' + torch.__version__"

COPY knowledge_base ./knowledge_base
COPY rag_core ./rag_core
COPY deploy/docker/entrypoint.sh /entrypoint.sh
COPY deploy/docker/codelens-sandbox.c /tmp/codelens-sandbox.c
COPY deploy/docker/build_jail.py /tmp/build_jail.py

# gcc is only needed to compile the sandbox helper. The jail is a copy of the
# standard library with device nodes, not the application tree.
RUN mkdir -p /usr/local/libexec \
    && apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && gcc -O2 -Wall -Wextra -o /usr/local/libexec/codelens-sandbox /tmp/codelens-sandbox.c \
    && python /tmp/build_jail.py /opt/codelens-jail \
    && apt-get purge -y gcc libc6-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* /tmp/codelens-sandbox.c /tmp/build_jail.py

RUN groupadd --gid 10001 codelens \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin codelens \
    && groupadd --gid 10002 sandbox \
    && useradd --uid 10002 --gid 10002 --no-create-home --shell /usr/sbin/nologin sandbox \
    && mkdir -p /data/chroma /cache/huggingface \
    && chown root:codelens /usr/local/libexec/codelens-sandbox \
    && chmod 4750 /usr/local/libexec/codelens-sandbox \
    && chown -R codelens:codelens /app /data /cache \
    && chmod -R u+rwX,g+rX,o-rwx /app /data /cache \
    && chmod 755 /entrypoint.sh

USER codelens

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=300s --retries=10 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=8).read()"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "uvicorn", "rag_core.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-keep-alive", "75"]
