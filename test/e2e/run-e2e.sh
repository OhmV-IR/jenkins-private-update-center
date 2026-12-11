#!/bin/sh
# End-to-end test of the private update center, using only local throwaway containers:
#   1. starts a Nexus, gives it a read-only user for the update center, uploads two demo plugins
#   2. starts the update center and checks that it publishes a signed update-center.json
#   3. starts a Jenkins that trusts the update center's certificate and has the private site
#      configured next to the default one (jenkins/private-update-site.groovy)
#   4. installs a plugin from Nexus through Jenkins, uploads a newer version with a new
#      dependency, and checks that Jenkins offers the update, installs it and the dependency,
#      and runs the new version after a restart
#
# Usage: test/e2e/run-e2e.sh            (needs docker with the compose plugin, curl, python3)
#        KEEP=1 test/e2e/run-e2e.sh     leaves the containers running afterwards
#        UC_IMAGE=my/image:tag ...      tests an image you already built instead of building one
set -eu
cd "$(dirname "$0")"
E2E_NEXUS_PORT=${E2E_NEXUS_PORT:-18081}; E2E_UC_PORT=${E2E_UC_PORT:-18089}; E2E_JENKINS_PORT=${E2E_JENKINS_PORT:-18080}
export E2E_NEXUS_PORT E2E_UC_PORT E2E_JENKINS_PORT
NEXUS=http://127.0.0.1:$E2E_NEXUS_PORT; UC=http://127.0.0.1:$E2E_UC_PORT; JENKINS=http://127.0.0.1:$E2E_JENKINS_PORT
JENKINS_IMAGE=${E2E_JENKINS_IMAGE:-jenkins/jenkins:lts-jdk21}
NEXUS_ADMIN_PASS=e2e-admin-pass
SITE=ohmvir-nexus
DC="docker compose"
WORK="$PWD/work"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }
wait_for() { # wait_for <description> <seconds> <command...>
    desc=$1; secs=$2; shift 2; i=0
    until "$@" >/dev/null 2>&1; do
        i=$((i + 3)); [ "$i" -ge "$secs" ] && fail "timed out waiting for $desc"; sleep 3
    done
}
cleanup() {
    if [ "${KEEP:-0}" = 1 ]; then echo "KEEP=1: containers left running (docker compose -f $PWD/docker-compose.yml down -v to remove)"; return; fi
    $DC down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

crumb_curl() { # crumb_curl <curl args...>: a Jenkins request with a CSRF crumb, like the UI sends
    jar=$(mktemp)
    crumb=$(curl -fsS -c "$jar" "$JENKINS/crumbIssuer/api/json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["crumbRequestField"] + ":" + d["crumb"])')
    curl -fsS -b "$jar" -H "$crumb" "$@"; rc=$?; rm -f "$jar"; return $rc
}
groovy() { crumb_curl --data-urlencode "script@$1" "$JENKINS/scriptText"; }
groovy_text() { f=$(mktemp); printf '%s\n' "$1" > "$f"; groovy "$f"; rm -f "$f"; }
plugin_page() { curl -fsS "$JENKINS/$1/" 2>/dev/null || true; }

build_plugin() { # build_plugin <artifactId> <version> [deps]
    docker run --rm -u root -v "$PWD/build-demo-plugin.sh:/build.sh:ro" -v "$WORK/plugins:/out" \
        --entrypoint sh "$JENKINS_IMAGE" /build.sh "$1" "$2" /out "${3:-}" >/dev/null 2>&1 \
        || fail "could not build demo plugin $1 $2"
}
upload_plugin() { # upload_plugin <artifactId> <version>
    for ext in pom hpi; do
        curl -fsS -u "admin:$NEXUS_ADMIN_PASS" --upload-file "$WORK/plugins/$1-$2.$ext" \
            "$NEXUS/repository/maven-releases/io/ohmvir/jenkins/$1/$2/$1-$2.$ext" || fail "upload of $1-$2.$ext failed"
    done
    echo "uploaded $1 $2 to Nexus"
}
published_version() { # published_version <plugin>: version in the update center's current JSON
    curl -fsS "$UC/update-center.actual.json" | python3 -c "import json,sys; print(json.load(sys.stdin)['plugins'].get('$1', {}).get('version', ''))"
}

$DC down -v --remove-orphans >/dev/null 2>&1 || true
rm -rf "$WORK"; mkdir -p "$WORK/plugins" "$WORK/rootCAs"

step "Building demo plugins"
build_plugin private-uc-demo 1.0.0
build_plugin private-uc-demo-lib 1.0.0
build_plugin private-uc-demo 1.1.0 private-uc-demo-lib:1.0.0
ls "$WORK/plugins"

step "Starting Nexus"
$DC up -d nexus
wait_for "Nexus to start" 300 curl -fsS "$NEXUS/service/rest/v1/status/writable"
if initial=$($DC exec -T nexus cat /nexus-data/admin.password 2>/dev/null); then
    curl -fsS -u "admin:$initial" -X PUT -H 'Content-Type: text/plain' --data "$NEXUS_ADMIN_PASS" \
        "$NEXUS/service/rest/v1/security/users/admin/change-password"
fi
nx() { curl -fsS -u "admin:$NEXUS_ADMIN_PASS" -H 'Content-Type: application/json' "$@"; }
nx -X PUT --data '{"enabled":false,"userId":"anonymous","realmName":"NexusAuthorizingRealm"}' "$NEXUS/service/rest/v1/security/anonymous" >/dev/null
nx -X POST --data '{"id":"jenkins-update-center-read","name":"jenkins-update-center-read","description":"Read-only access for the Jenkins update center","privileges":["nx-repository-view-maven2-maven-releases-read","nx-repository-view-maven2-maven-releases-browse","nx-search-read"],"roles":[]}' "$NEXUS/service/rest/v1/security/roles" >/dev/null
nx -X POST --data '{"userId":"update-center","firstName":"Update","lastName":"Center","emailAddress":"update-center@example.invalid","password":"uc-reader-pass","status":"active","roles":["jenkins-update-center-read"]}' "$NEXUS/service/rest/v1/security/users" >/dev/null
echo "Nexus is up, anonymous access off, read-only user 'update-center' created"
upload_plugin private-uc-demo 1.0.0
upload_plugin private-uc-demo-lib 1.0.0

step "Starting the update center"
if [ -n "${UC_IMAGE:-}" ]; then $DC up -d --no-build uc; else $DC up -d --build uc; fi
wait_for "the update center to publish private-uc-demo 1.0.0" 120 sh -c "[ \"\$(curl -fsS $UC/update-center.actual.json | python3 -c \"import json,sys; print(json.load(sys.stdin)['plugins'].get('private-uc-demo', {}).get('version', ''))\")\" = 1.0.0 ]"
curl -fsS "$UC/healthz"; echo
curl -fsS "$UC/update-center.json" | head -c 120; echo " ..."
curl -fsS -o "$WORK/rootCAs/$SITE.crt" "$UC/update-center.crt"
openssl x509 -in "$WORK/rootCAs/$SITE.crt" -noout -subject -enddate 2>/dev/null || true

step "Starting Jenkins with the private site next to the default one"
$DC up -d jenkins
wait_for "Jenkins to start" 300 curl -fsS "$JENKINS/login"
wait_for "the init script" 120 sh -c "$DC logs jenkins 2>&1 | grep -q 'refresh of .$SITE.'"
$DC logs jenkins 2>&1 | grep '\[private-update-site\]'
$DC logs jenkins 2>&1 | grep -q "refresh of '$SITE': OK" || fail "Jenkins did not accept the private update site (signature or download problem)"
groovy ../../jenkins/check-update-sites.groovy

step "Installing private-uc-demo 1.0.0 from Nexus, the way the Available plugins page does"
crumb_curl -o /dev/null --data-urlencode "plugin.private-uc-demo.$SITE=on" --data-urlencode dynamicLoad=Install "$JENKINS/pluginManager/install"
wait_for "private-uc-demo 1.0.0 to run" 120 sh -c "curl -fsS $JENKINS/private-uc-demo/ | grep -q '1.0.0 is running'"
echo "GET $JENKINS/private-uc-demo/ -> $(plugin_page private-uc-demo)"

step "Publishing private-uc-demo 1.1.0, which adds a dependency on private-uc-demo-lib"
upload_plugin private-uc-demo 1.1.0
wait_for "the update center to publish 1.1.0" 120 sh -c "[ \"\$(curl -fsS $UC/update-center.actual.json | python3 -c \"import json,sys; print(json.load(sys.stdin)['plugins'].get('private-uc-demo', {}).get('version', ''))\")\" = 1.1.0 ]"
$DC logs uc 2>&1 | grep -E 'Published|private-uc-demo' | tail -3

step "Check now in Jenkins, then update from the Updates page"
crumb_curl -o /dev/null -X POST "$JENKINS/pluginManager/checkUpdatesServer" || true
groovy ../../jenkins/check-update-sites.groovy | tee "$WORK/sites.txt"
grep -q "private-uc-demo 1.0.0 -> 1.1.0 (from '$SITE')" "$WORK/sites.txt" || fail "Jenkins does not offer the 1.1.0 update"
crumb_curl -o /dev/null --data-urlencode "plugin.private-uc-demo.$SITE=on" --data-urlencode dynamicLoad=Install "$JENKINS/pluginManager/install"
wait_for "the update to download" 120 sh -c "curl -fsS $JENKINS/private-uc-demo-lib/ | grep -q 'is running'"
groovy_text 'jenkins.model.Jenkins.get().updateCenter.jobs.findAll { it instanceof hudson.model.UpdateCenter.DownloadJob }.each { println "${it.name}: ${it.status.class.simpleName}" }'

step "Restarting Jenkins to load the updated plugin"
# Same effect as "Restart Jenkins when installation is complete" in the UI.
$DC restart jenkins
wait_for "Jenkins to come back with 1.1.0" 300 sh -c "curl -fsS $JENKINS/private-uc-demo/ | grep -q '1.1.0 is running'"
echo "GET $JENKINS/private-uc-demo/     -> $(plugin_page private-uc-demo)"
echo "GET $JENKINS/private-uc-demo-lib/ -> $(plugin_page private-uc-demo-lib)"
groovy_text 'def j = jenkins.model.Jenkins.get(); ["private-uc-demo","private-uc-demo-lib"].each { n -> def p = j.pluginManager.getPlugin(n); println "installed: ${n} ${p.version} active=${p.active}" }; println "update sites: " + j.updateCenter.sites.collect { it.id + " -> " + it.url }.join(", ")'
$DC logs uc 2>&1 | grep 'GET /download/' || true

step "PASSED: Jenkins installed and updated plugins from Nexus through the private update center"
