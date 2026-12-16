# The demo in GitHub Codespaces (see devcontainer.json). ffmpeg makes the demo channels'
# video and plays them in browsers; the font is for the channel names.
FROM mcr.microsoft.com/devcontainers/python:1-3.12-bookworm
# (The image's Yarn package list has an expired key, which stops apt: Yarn isn't needed.)
RUN rm -f /etc/apt/sources.list.d/yarn.list \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
