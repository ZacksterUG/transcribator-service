FROM rust:1-slim-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release && cargo clean --release -p ref-rust && rm -rf src
COPY src ./src
RUN cargo build --release

FROM debian:bookworm-slim
COPY --from=build /src/target/release/ref-rust /ref
EXPOSE 8080
ENTRYPOINT ["/ref"]
