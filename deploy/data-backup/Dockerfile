# Copie hors du NAS de l'état de mc-admin : rclone parle à Proton Drive, age chiffre.
# age vient de sa source officielle : celui d'Alpine (1.2) ne connaît pas les
# clés post-quantiques (age1pq…). Même version que celle du Mac.
FROM golang:1.26-alpine AS age
RUN CGO_ENABLED=0 go install filippo.io/age/cmd/age@v1.4.0 \
 && CGO_ENABLED=0 go install filippo.io/age/cmd/age-keygen@v1.4.0

FROM rclone/rclone:1.74.0
# tar : la version GNU, celle de BusyBox ne sait pas réunir deux dossiers.
RUN apk add --no-cache curl sqlite tar tini tzdata
COPY --from=age /go/bin/age /go/bin/age-keygen /usr/local/bin/
COPY run.sh /app/run.sh
RUN chmod 0755 /app/run.sh
ENV HOME=/tmp XDG_CACHE_HOME=/tmp RCLONE_CONFIG=/config/rclone.conf
ENTRYPOINT ["/sbin/tini", "--", "/app/run.sh"]
