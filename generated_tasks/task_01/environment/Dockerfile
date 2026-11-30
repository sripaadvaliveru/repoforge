FROM python:3.12-slim

# git is required to check out the exact base commit and to apply the
# reference patch during oracle validation. `less` is required by click's
# echo_via_pager tests (PAGER=less), which do not skip when it is missing.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git less \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install the target repository pinned to the recorded base commit.
RUN git clone https://github.com/pallets/click.git . \
    && git checkout cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 \
    && git rev-parse HEAD \
    && test -z "$(git status --porcelain)"

# Test tooling matches the versions verified by the factory baseline.
RUN pip install --no-cache-dir pytest==8.4.1 pytest-json-ctrf==0.3.5 \
    && pip install --no-cache-dir -e .
