# Allowlisting egress proxy for sandbox containers in "proxy" network mode (Squid).
# Domain-level control only: it does not inspect request content and caches nothing.
# 0.2.0: Squid instead of tinyproxy, which relayed an npm install about 30 times slower.
# 0.2.1: mirror hosts pinned to their IPv4 addresses (Squid gave up on registry.npmjs.org when its
#        first 10 addresses were IPv6 on a network without IPv6: every npm request got 502).
FROM alpine:3.22

RUN apk add --no-cache squid ca-certificates \
    && mkdir -p /etc/ai-factory

COPY squid.conf.template /etc/ai-factory/squid.conf.template
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0555 /usr/local/bin/entrypoint.sh

USER squid
EXPOSE 8888
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
