# Linux / WSL
BIN := $(CURDIR)/build/release
JOBS ?= 2
.PHONY: all server client tools test cluster cluster-test
all: server client tools

server:
	cmake -S . -B build/core -DCMAKE_BUILD_TYPE=Release
	cmake --build build/core -j$(JOBS)
	cmake --install build/core --prefix "$(BIN)"

client:
	mkdir -p "$(BIN)"
	cd native && GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags="-H=windowsgui -s -w" -o "$(BIN)/mwob.exe" ./cmd/client

tools:
	mkdir -p "$(BIN)"
	cd native && for t in bench status stats; do go build -trimpath -o "$(BIN)/mwob-$$t" ./cmd/$$t || exit 1; done

test: server
	cd build/core && ctest --output-on-failure
	cd native && MWOB_CLUSTER_BIN= MWOB_RELAY_BIN="$(BIN)/mwob-relay" go test -count=1 ./...

cluster:
	cmake -S relay -B build/cluster-release -DCMAKE_BUILD_TYPE=Release -DMWOB_CLUSTER=ON -DMWOB_KAFKA=ON
	cmake --build build/cluster-release -j$(JOBS)
	cmake --build build/cluster-release --target mwob-kafka-test

cluster-test: cluster
	cd build/cluster-release && ctest --output-on-failure
	cd native && MWOB_CLUSTER_BIN="$(CURDIR)/build/cluster-release" MWOB_RELAY_BIN="$(CURDIR)/build/cluster-release/mwob-relay" go test -count=1 ./...
