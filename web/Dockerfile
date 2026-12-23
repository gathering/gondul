# syntax=docker/dockerfile:1
# Gondul frontend: static files served by nginx, /api proxied to the Gondul API.
FROM nginx:1.31-alpine

# host:port of the Gondul API, as seen from this container
ENV GONDUL_API_UPSTREAM=api:8080 \
    # "off" disables HTTP basic auth; any other value enables it and is used as the realm.
    # When enabled, mount an htpasswd file at /etc/nginx/htpasswd.
    GONDUL_AUTH_BASIC=off \
    # Makes the nginx image export NGINX_LOCAL_RESOLVERS from /etc/resolv.conf
    NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1

COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template

COPY index.html favicon.ico favicon-32x32.png /usr/share/nginx/html/
COPY css /usr/share/nginx/html/css
COPY js /usr/share/nginx/html/js
COPY img /usr/share/nginx/html/img

EXPOSE 80
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1/healthz"]
