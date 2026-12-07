# Update only DNS routing fields in AdGuard Home's standard emitted YAML.
# Passwords, filters, rewrites, client settings and unrelated YAML remain intact.
function field(key) {
    seen[key] = 1
    if (key == "port") print "  port: 53"
    else if (key == "upstream_dns") {
        print "  upstream_dns:"
        print "    - 127.0.0.1:5335"
    }
    else if (key == "upstream_dns_file") print "  upstream_dns_file: \"\""
    else if (key == "fallback_dns") print "  fallback_dns: []"
}
function finish() {
    if (!seen["port"]) field("port")
    if (!seen["upstream_dns"]) field("upstream_dns")
    if (!seen["upstream_dns_file"]) field("upstream_dns_file")
    if (!seen["fallback_dns"]) field("fallback_dns")
}
/^dns:[[:space:]]*(#.*)?$/ {
    if (found++) exit 2
    inside = 1
    print
    next
}
inside && /^[^[:space:]#]/ {
    finish()
    inside = 0
    skip = 0
}
inside && /^  [A-Za-z_][A-Za-z0-9_]*:/ {
    skip = 0
    key = $0
    sub(/^  /, "", key)
    sub(/:.*/, "", key)
    if (key == "port" || key == "upstream_dns" || key == "upstream_dns_file" || key == "fallback_dns") {
        field(key)
        skip = 1
        next
    }
}
inside && skip { next }
{ print }
END {
    if (!found) exit 2
    if (inside) finish()
}
