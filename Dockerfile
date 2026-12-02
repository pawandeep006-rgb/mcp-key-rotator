FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/mcp-key-rotator
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 rotator
USER rotator
WORKDIR /home/rotator

ENTRYPOINT ["mcp-key-rotator"]
CMD ["--help"]
