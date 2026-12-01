FROM golang:1.27.4-alpine AS build

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/api ./cmd/api

# Distroless static runtime: CA bundle, tzdata and a nonroot user, no shell and
# no apk database. The binary is static (CGO_ENABLED=0). Same base and reason
# as backend/ingest/Dockerfile (issue #216).
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

COPY --from=build /out/api /usr/local/bin/sentinel-api

USER 65532:65532
EXPOSE 8080
CMD ["/usr/local/bin/sentinel-api"]
