pipeline {
    agent { label 'docker-linux' }
    environment {
        NEXUS_URL = 'https://nexus.ohmvir.dev/repository/maven-releases/'
    }
    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }
        stage('Build and test') {
            steps {
                withCredentials([
                    usernamePassword(credentialsId: 'nexus-credentials', usernameVariable: 'NEXUS_USER', passwordVariable: 'NEXUS_PASS'),
                    string(credentialsId: 'nexus-cf-access-client-id', variable: 'CF_ACCESS_CLIENT_ID'),
                    string(credentialsId: 'nexus-cf-access-client-secret', variable: 'CF_ACCESS_CLIENT_SECRET')
                ]) {
                    sh '''
                        set +x
                        set -eu
                        IMAGE="localhost:5000/jenkins-update-center:${BUILD_NUMBER}"
                        TEST_CONTAINER="jenkins-update-center-test-${BUILD_NUMBER}"
                        cleanup() {
                            docker rm -f "$TEST_CONTAINER" >/dev/null 2>&1 || true
                        }
                        trap cleanup EXIT

                        echo "Building test image ${IMAGE}..."
                        docker build -t "$IMAGE" .
                        echo "Starting test container ${TEST_CONTAINER}..."
                        # No published port: the checks run inside the container, so they work
                        # whether this agent runs on the Docker host or in a container next to it.
                        docker run -d --name "$TEST_CONTAINER" \
                            --env NEXUS_URL --env NEXUS_USER --env NEXUS_PASS \
                            --env CF_ACCESS_CLIENT_ID --env CF_ACCESS_CLIENT_SECRET \
                            --env UPDATE_CENTER_URL=http://127.0.0.1 \
                            "$IMAGE"

                        echo "Container started; waiting for the first generation from Nexus..."
                        READY=false
                        for attempt in $(seq 1 60); do
                            if [ "$(docker inspect -f '{{.State.Running}}' "$TEST_CONTAINER" 2>/dev/null)" != true ]; then
                                echo "The update center container stopped. Its logs:"
                                docker logs --tail 80 "$TEST_CONTAINER" || true
                                exit 1
                            fi
                            # The generator logs a failure and retries later; a CI run stops at the first one.
                            if docker logs "$TEST_CONTAINER" 2>&1 | grep -q "Update center generation failed"; then
                                echo "The first generation from Nexus failed. Container logs:"
                                docker logs --tail 80 "$TEST_CONTAINER" || true
                                exit 1
                            fi
                            if docker exec "$TEST_CONTAINER" python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1/update-center.json', timeout=5).read()" >/dev/null 2>&1; then
                                READY=true
                                break
                            fi
                            if [ "$((attempt % 6))" -eq 0 ]; then
                                echo "Still waiting for update-center.json (${attempt}/60 checks):"
                                docker logs --tail 5 "$TEST_CONTAINER" || true
                            fi
                            sleep 5
                        done
                        if [ "$READY" != true ]; then
                            echo "Timed out waiting for update-center.json after 5 minutes. Container logs:"
                            docker logs --tail 80 "$TEST_CONTAINER"
                            exit 1
                        fi

                        echo "Update-center is ready; validating its JSON..."
                        docker exec "$TEST_CONTAINER" python3 -c "
import base64, hashlib, json, urllib.request
text = urllib.request.urlopen('http://127.0.0.1/update-center.json', timeout=15).read().decode()
wrapper = 'updateCenter.post('
assert text.startswith(wrapper) and text.rstrip().endswith(');'), 'invalid update-center wrapper'
document = json.loads(text[len(wrapper):-2].strip())
plugins = document.get('plugins')
assert str(document.get('updateCenterVersion')) == '1', 'unexpected update-center version'
assert isinstance(plugins, dict) and plugins, 'Nexus produced no plugin entries'
assert document.get('signature', {}).get('correct_signature'), 'update-center.json is not signed'
assert 'core' not in document or document['core'].get('version'), 'core entry without a version breaks Jenkins'
# Check the signature the same way Jenkins does: canonical JSON without the signature, SHA-512 with RSA.
import sys
sys.path.insert(0, '/opt/update-center')
from update_center import canonical_json
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
signature = document.pop('signature')
payload = canonical_json(document).encode('utf-8')
assert hashlib.sha512(payload).hexdigest() == signature['correct_digest512'], 'digest does not match the document'
cert = x509.load_der_x509_certificate(base64.b64decode(signature['certificates'][0]))
cert.public_key().verify(bytes.fromhex(signature['correct_signature512']), payload, padding.PKCS1v15(), hashes.SHA512())
for name, plugin in plugins.items():
    assert plugin['url'].startswith('http://127.0.0.1/download/plugins/'), 'unexpected download URL: ' + plugin['url']
name, plugin = sorted(plugins.items(), key=lambda item: item[1]['size'])[0]
data = urllib.request.urlopen(plugin['url'], timeout=60).read()
assert base64.b64encode(hashlib.sha256(data).digest()).decode() == plugin['sha256'], 'checksum mismatch for ' + name
urllib.request.urlopen('http://127.0.0.1/update-center.crt', timeout=15).read()
print('Validated signed update-center with %d plugins; downloaded %s %s' % (len(plugins), name, plugin['version']))
"

                        echo "Validated ${IMAGE}."
                    '''
                }
            }
        }
        stage('Push') {
            // Only master publishes; PR and other branch builds stop after testing.
            when { branch 'master' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'docker_server_priv_registry', usernameVariable: 'DOCKER_USER', passwordVariable: 'DOCKER_PASS')]) {
                    sh '''
                        set +x
                        set -eu
                        DOCKER_CONFIG="$(mktemp -d)"
                        export DOCKER_CONFIG
                        cleanup() {
                            docker logout localhost:5000 >/dev/null 2>&1 || true
                            rm -rf "$DOCKER_CONFIG"
                        }
                        trap cleanup EXIT

                        docker tag "localhost:5000/jenkins-update-center:${BUILD_NUMBER}" localhost:5000/jenkins-update-center:latest
                        printf '%s' "$DOCKER_PASS" | docker login localhost:5000 --username "$DOCKER_USER" --password-stdin
                        docker push localhost:5000/jenkins-update-center:latest
                    '''
                }
            }
        }
    }
}
