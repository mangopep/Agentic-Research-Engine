# The official image with Alpine security updates applied. The Jaeger binary is unchanged.
FROM jaegertracing/jaeger:2.23.0@sha256:3823829974ccfc2485d2e48b165579091f32295022ae80ca49704e2f4834116e
USER 0
RUN apk upgrade --no-cache
USER 10001:10001
