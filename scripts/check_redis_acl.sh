#!/usr/bin/env sh
# Проверка прав учётной записи Router в общем Redis событий (k27).
#
# Обязательно: REDIS_EVENTS_URL с учётной записью Router.
# Для TLS-подключения можно задать REDIS_EVENTS_CA_FILE.
#
# Скрипт добавляет в поток одну синтетическую запись и не удаляет её:
# учётной записи Router разрешён только XADD. Запускать на стенде/тесте,
# а не на рабочем потоке событий.

set -eu

if [ -z "${REDIS_EVENTS_URL:-}" ]; then
    echo "FAIL: REDIS_EVENTS_URL is not set" >&2
    exit 2
fi

STREAM="${REDIS_EVENTS_STREAM:-gateway:events:v2}"
REDIS_CLI="${REDIS_CLI:-redis-cli}"
PROBE='{"check":"router-redis-acl"}'
TLS_CA="${REDIS_EVENTS_CA_FILE:-}"

run_cli() {
    if [ "${REDIS_EVENTS_URL#rediss://}" != "$REDIS_EVENTS_URL" ]; then
        if [ -n "$TLS_CA" ]; then
            "$REDIS_CLI" -u "$REDIS_EVENTS_URL" --no-auth-warning --tls \
                --cacert "$TLS_CA" --raw "$@"
        else
            "$REDIS_CLI" -u "$REDIS_EVENTS_URL" --no-auth-warning --tls \
                --raw "$@"
        fi
    else
        "$REDIS_CLI" -u "$REDIS_EVENTS_URL" --no-auth-warning --raw "$@"
    fi
}

overall=0
echo "Redis ACL check: stream=$STREAM"

# XADD обязан пройти. Успешный ответ - идентификатор записи вида <ms>-<seq>.
if xadd_out=$(run_cli XADD "$STREAM" '*' event "$PROBE" 2>&1); then
    xadd_rc=0
else
    xadd_rc=$?
fi
case "$xadd_out" in
    [0-9]*-[0-9]*)
        echo "XADD: PASS (must pass), entry=$xadd_out"
        ;;
    *)
        echo "XADD: FAIL (must pass, rc=$xadd_rc): $xadd_out"
        overall=1
        ;;
esac

# Чтение запрещено: ожидаем именно отказ ACL (NOPERM), а не пустой ответ.
check_denied() {
    name="$1"
    shift
    if out=$(run_cli "$@" 2>&1); then
        rc=0
    else
        rc=$?
    fi
    case "$out" in
        *NOPERM*|*"no permissions"*)
            echo "$name: PASS (denied), rc=$rc: $out"
            ;;
        *)
            echo "$name: FAIL (must be denied, rc=$rc): $out"
            overall=1
            ;;
    esac
}

check_denied XREAD XREAD COUNT 1 STREAMS "$STREAM" 0-0
check_denied XRANGE XRANGE "$STREAM" - +
check_denied XLEN XLEN "$STREAM"

if [ "$overall" -eq 0 ]; then
    echo "RESULT: PASS"
    exit 0
else
    echo "RESULT: FAIL"
    exit 1
fi
