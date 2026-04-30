FROM debian:bookworm-slim AS build

# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc-arm-none-eabi \
    libnewlib-arm-none-eabi \
    cmake \
    make \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

COPY Projects/ Projects/
COPY Drivers/ Drivers/
COPY Utilities/ Utilities/

WORKDIR /src/Projects/STM32MP257F-DK/Demonstrations/CM0PLUS_DEMO

RUN cmake -B build && cmake --build build

FROM scratch
COPY --from=build \
     /src/Projects/STM32MP257F-DK/Demonstrations/CM0PLUS_DEMO/build/CM0PLUS_DEMO_NonSecure.elf \
     /CM0PLUS_DEMO_NonSecure.elf

ENTRYPOINT ["/CM0PLUS_DEMO_NonSecure.elf"]
