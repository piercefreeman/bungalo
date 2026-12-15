# Build the Next.js frontend
FROM node:20-bullseye AS frontend_build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ .
ENV NEXT_TELEMETRY_DISABLED=1
RUN npm run build

# Install uv
FROM rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134 AS rclone
FROM ubuntu:24.04
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone

# Install system dependencies
RUN apt-get update && apt-get install -y \
    nut \
    openssh-client \
    usbutils \
    git \
    procps \
    docker.io \
    iptables \
    supervisor \
    && rm -rf /var/lib/apt/lists/*

# Set up NUT user and permissions
RUN groupadd -g 999 nut || true && \
    useradd -r -g nut -u 999 nut || true && \
    mkdir -p /var/run/nut /var/lib/nut /etc/nut && \
    chown nut:nut /var/run/nut /var/lib/nut /etc/nut && \
    chmod 750 /var/run/nut /var/lib/nut /etc/nut

# Our usb devices are owned by root (see ls -la /dev/bus/usb), so we need
# to add nut to the root group
RUN usermod -aG root nut

# Remove the default nut files because these will be added during
# bootstrapping in Python
RUN rm -rf /etc/nut/nut.conf /etc/nut/ups.conf /etc/nut/upsd.conf /etc/nut/upsd.users

# Change the working directory to the `app` directory
WORKDIR /app

# Install dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-project

# Copy the project into the image
ADD . /app

COPY --from=frontend_build /app/frontend/out /app/frontend/out

# Sync the project
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

# Create necessary directories
RUN mkdir -p /root/.bungalo

# Set up Docker-in-Docker
# Create directory for Docker daemon data
RUN mkdir -p /var/lib/docker

# Configure Docker daemon for DinD
RUN mkdir -p /etc/docker && \
    echo '{"storage-driver": "vfs", "hosts": ["unix:///var/run/docker.sock"]}' > /etc/docker/daemon.json

# Create startup script that launches Docker daemon then Bungalo
COPY scripts/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV DOCKER_HOST=unix:///var/run/docker.sock

# Run entrypoint script
CMD ["/entrypoint.sh"]
