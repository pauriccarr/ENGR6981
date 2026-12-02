# Fault recommender, with what it needs to build the checkout agent inside the pod:
# the Go toolchain, every Go module the agent uses (so builds run with GOPROXY=off),
# and imgbuild, which assembles and pushes the image without a Docker daemon.

FROM golang:1.25 AS go
WORKDIR /b
COPY imgbuild/ ./imgbuild/
RUN cd imgbuild && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/imgbuild .
# the agent's go.mod/go.sum (copy them again from src/checkoutservice_agent when the agent's deps change)
COPY buildenv/go.mod buildenv/go.sum ./agentmods/
RUN cd agentmods && GOMODCACHE=/gomod GOFLAGS=-mod=mod go mod download all

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv \
    PATH=/usr/local/go/bin:$PATH \
    GOMODCACHE=/opt/gomod \
    GOPROXY=off \
    GOFLAGS=-mod=mod \
    GOTOOLCHAIN=local \
    CGO_ENABLED=0 \
    BUILD_DIR=/build

COPY --from=go /usr/local/go /usr/local/go
COPY --from=go /gomod /opt/gomod
COPY --from=go /out/imgbuild /usr/local/bin/imgbuild
RUN chmod -R a+rX /opt/gomod

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
