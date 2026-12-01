FROM golang:1.27.4-alpine AS build

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/ingest ./cmd/ingest \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/migrate ./cmd/migrate

# Distroless static runtime: CA bundle, tzdata and a nonroot user, no shell and
# no apk database. The binaries are static (CGO_ENABLED=0). The previous
# alpine:3.22 base shipped libcrypto3/libssl3 3.5.9-r0 and zlib 1.3.2-r1, which
# grype flags as fixed high/critical CVEs (issue #216); no Alpine tag carried
# the fixed packages at the time of this change.
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

COPY --from=build /out/ingest /usr/local/bin/ingest
COPY --from=build /out/migrate /usr/local/bin/migrate

USER 65532:65532
CMD ["/usr/local/bin/ingest"]
