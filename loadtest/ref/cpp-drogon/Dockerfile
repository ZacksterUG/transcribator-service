FROM debian:trixie-slim
# Drogon 1.9 из репозитория Debian (libdrogon-dev); сборка одного файла занимает несколько секунд.
# Зеркало Debian иногда обрывает соединение, поэтому установка повторяется до трёх раз.
RUN for i in 1 2 3; do \
      apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --fix-missing \
        g++ libdrogon-dev libjsoncpp-dev libpq-dev libhiredis-dev && break; \
      sleep 5; done
WORKDIR /src
COPY main.cpp .
RUN g++ -std=c++20 -O2 -I/usr/include/jsoncpp -o /ref main.cpp -ldrogon -ltrantor -ljsoncpp \
    && apt-get purge -y -qq g++ && apt-get autoremove -y -qq && rm -rf /var/lib/apt/lists/*
EXPOSE 8080
CMD ["/ref"]
