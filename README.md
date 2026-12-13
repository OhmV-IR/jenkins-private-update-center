# Jenkins private update center for Nexus

Lets Jenkins install and update your own plugins from a Nexus Maven repository, while it
keeps using the official Jenkins update center for every public plugin.

```
 mvn deploy            every 5 min: search,          update-center.json +        Jenkins plugin manager:
 your plugin ───────▶ Nexus ◀──── download, sign ──── this service ◀──── .hpi files ────── "ohmvir-nexus" site
                                                                                            + "default" site
                                                                                              (updates.jenkins.io)
```

Jenkins supports several update sites at once. This service publishes one extra, signed
update site built from the `.hpi`/`.jpi` files in a Nexus repository. Jenkins shows those
plugins on its normal **Available plugins** and **Updates** pages, next to the public ones.

- Only needs read access to Nexus. Jenkins downloads plugins from this service, so Jenkins
  never needs Nexus or Cloudflare Access credentials.
- Signs its metadata with the same scheme as the official update center, so Jenkins keeps
  checking signatures. You add one certificate to Jenkins; nothing is switched off.
- One Python file and one container. No connection to the internet is needed.

## What changed from the earlier version

The earlier image compiled jenkins-infra's `update-center2` at build time and pointed it at a
fake Artifactory built on top of Nexus. That chain broke in several places: the build needs
`repo.jenkins-ci.org`, `update-center2` stops with an error when `GITHUB_USERNAME` is unset
(the script set it to an empty string, so it went to GitHub anyway), and every run downloads
data from `updates.jenkins.io`, `reports.jenkins.io` and GitHub that a private repository does
not need. It is replaced by `update_center.py`, which reads Nexus directly and writes only what
Jenkins needs. The environment variables, the volume and the signing key stay the same, so an
existing setup keeps working after the upgrade (see [Upgrading](#upgrading-from-the-earlier-version)).

## 1. Prepare Nexus

Use a Maven 2 hosted repository for your plugins, for example `maven-releases`. Publish
plugins to it the usual way (`mvn deploy` from the plugin project). The service picks up every
`.hpi` or `.jpi` asset in the repository and uses the newest version of each plugin.

Create a read-only account for the update center (**Settings > Security**):

1. **Roles > Create role**, type Nexus role, id `jenkins-update-center-read`, with the privileges
   - `nx-repository-view-maven2-maven-releases-read`
   - `nx-repository-view-maven2-maven-releases-browse`
   - `nx-search-read`

   (Replace `maven-releases` with your repository name.)
2. **Users > Create local user**, for example `jenkins-update-center`, with only that role.

If the repository allows anonymous reads you can skip the account and leave `NEXUS_USER` and
`NEXUS_PASS` empty.

If Nexus is behind Cloudflare Access, create a service token in Cloudflare Zero Trust
(**Access > Service auth**), add a Service Auth policy for it to the Nexus application, and put the
token in `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`. Those are only used by this service.

## 2. Run the update center

On a Docker host that Jenkins can reach:

```sh
git clone https://github.com/OhmV-IR/jenkins-private-update-center.git
cd jenkins-private-update-center
cp .env.example .env
# edit .env: NEXUS_URL, NEXUS_USER, NEXUS_PASS, UPDATE_CENTER_URL (and CF_* if needed)
docker compose up -d --build
docker compose logs -f
```

A working start looks like this:

```
INFO Generating the update site signing key and certificate in /var/lib/update-center/signing
INFO Running as uid 10001
INFO Serving /var/lib/update-center/www on 0.0.0.0:80; Jenkins update site URL: http://jenkins-update-center/update-center.json
INFO Scanning Nexus repository 'maven-releases' at https://nexus.ohmvir.dev/repository/maven-releases/
INFO Published 2 plugin(s) to http://jenkins-update-center/update-center.json in 0.4s
INFO   private-uc-demo 1.1.0 (requires Jenkins 2.479.3)
```

`UPDATE_CENTER_URL` is the address **Jenkins** uses to reach this service, because the plugin
download links in the metadata are built from it. If Jenkins runs in the same Docker network,
that can be `http://jenkins-update-center`; otherwise use the host name and port, or the HTTPS
address of a reverse proxy in front of it. Jenkins can't log in to Cloudflare Access, so don't put
this service behind Access. Keep it on your private network or behind a reverse proxy that only
lets Jenkins in.

Check it from the Jenkins machine:

```sh
curl -fsS http://<update-center>/healthz                   # "ok"
curl -fsS http://<update-center>/update-center.json | head -c 200
curl -fsS -o ohmvir-nexus.crt http://<update-center>/update-center.crt
```

The service generates its signing key and certificate on first start and keeps them in the
`update_center_data` volume. Back that volume up: if the key is lost, a new one is made and you
have to give Jenkins the new certificate.

## 3. Connect Jenkins

### 3a. Trust the update center's certificate

Jenkins only accepts update sites signed by a certificate it trusts. It reads extra trusted
certificates from `$JENKINS_HOME/update-center-rootCAs/`, in addition to the ones built into
Jenkins, so the official update center keeps working.

```sh
mkdir -p $JENKINS_HOME/update-center-rootCAs
cp ohmvir-nexus.crt $JENKINS_HOME/update-center-rootCAs/ohmvir-nexus.crt
chown -R jenkins: $JENKINS_HOME/update-center-rootCAs     # the user Jenkins runs as
```

For Jenkins in Docker (`jenkins/jenkins` image):

```sh
docker exec -u root jenkins mkdir -p /var/jenkins_home/update-center-rootCAs
docker cp ohmvir-nexus.crt jenkins:/var/jenkins_home/update-center-rootCAs/ohmvir-nexus.crt
docker exec -u root jenkins chown -R jenkins: /var/jenkins_home/update-center-rootCAs
```

Restart Jenkins once afterwards, since it reads that folder at start.

### 3b. Add the update site

Pick one of the two.

**Every start, from a file (recommended).** Copy `jenkins/private-update-site.groovy` to
`$JENKINS_HOME/init.groovy.d/private-update-site.groovy` and set these in Jenkins' environment:

| Variable | Example | Meaning |
| --- | --- | --- |
| `PRIVATE_UPDATE_SITE_URL` | `http://jenkins-update-center/update-center.json` | Where Jenkins finds the site |
| `PRIVATE_UPDATE_SITE_ID` | `ohmvir-nexus` | Must match `UPDATE_CENTER_ID` (default `ohmvir-nexus`) |
| `PRIVATE_UPDATE_SITE_POSITION` | `first` | `first` (default) or `last`, see below |

With Docker Compose for Jenkins:

```yaml
    environment:
      PRIVATE_UPDATE_SITE_URL: http://jenkins-update-center/update-center.json
    volumes:
      - jenkins_home:/var/jenkins_home
      - ./jenkins-private-update-center/jenkins/private-update-site.groovy:/var/jenkins_home/init.groovy.d/private-update-site.groovy:ro
```

Jenkins' log then shows:

```
[private-update-site] configured 'ohmvir-nexus' -> http://jenkins-update-center/update-center.json (first of 2 sites)
[private-update-site] refresh of 'ohmvir-nexus': OK
```

**One time, by hand.** Open **Manage Jenkins > Script Console**, paste
`jenkins/private-update-site.groovy`, change the default `siteUrl` near the top to your URL, and
run it. The site is saved in `$JENKINS_HOME/hudson.model.UpdateCenter.xml` and survives restarts.

The script keeps the default site and puts the private site first. That order matters in two
ways. **Check now** refreshes the sites in order and stops at the first that fails, so with the
private site first it still refreshes when `updates.jenkins.io` can't be reached. And when both
sites have a plugin with the same name, Jenkins takes it from the first site, so your own build
of a plugin wins. Set `PRIVATE_UPDATE_SITE_POSITION=last` if you'd rather the public one win.

### 3c. Check both sites

Paste `jenkins/check-update-sites.groovy` into the Script Console. On a healthy setup:

```
site 'ohmvir-nexus' http://jenkins-update-center/update-center.json
    refresh: OK | plugins offered: 2
site 'default' https://updates.jenkins.io/update-center.json
    refresh: OK | plugins offered: 2000+
plugins with an update: 1
    private-uc-demo 1.0.0 -> 1.1.0 (from 'ohmvir-nexus')
```

## 4. Install and update plugins

- **Manage Jenkins > Plugins > Available plugins** lists your Nexus plugins with the public ones.
- **Updates** shows newer versions from either site. Press **Check now** after a release if you
  don't want to wait for Jenkins' own refresh (about once a day).
- A plugin's dependencies are resolved across both sites, so a private plugin can depend on public
  plugins and on other private plugins.
- New plugin versions show up in the update center within `SYNC_INTERVAL_SECONDS` (default 300)
  of being deployed to Nexus.

From scripts, use the same form the UI posts, naming the site:

```sh
curl -X POST -u admin:API_TOKEN "$JENKINS_URL/pluginManager/install" \
  --data-urlencode 'plugin.my-plugin.ohmvir-nexus=on' --data-urlencode 'dynamicLoad=Install'
```

`/pluginManager/installPlugins` only looks in the default site, so it answers "No such plugin" for
plugins that are only in Nexus.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `NEXUS_URL` | (required) | `https://<nexus>/repository/<repository>/` |
| `NEXUS_USER`, `NEXUS_PASS` | empty | Read-only Nexus account; both or neither |
| `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET` | empty | Cloudflare Access service token for Nexus; both or neither |
| `UPDATE_CENTER_URL` | (required) | Address Jenkins uses to reach this service |
| `UPDATE_CENTER_ID` | `ohmvir-nexus` | Site id; must match the id in Jenkins |
| `SYNC_INTERVAL_SECONDS` | `300` | How often Nexus is checked |
| `INCLUDE_SNAPSHOTS` | `false` | Also publish `-SNAPSHOT` versions |
| `LISTEN_PORT` | `80` | Port inside the container |
| `DATA_DIR` | `/var/lib/update-center` | Signing key, plugin cache and published site |
| `NEXUS_USER_AGENT` | `Apache-Maven/3.9.6` | User-Agent sent to Nexus, kept from the earlier version for proxies and WAF rules that only allow Maven clients |
| `LOG_LEVEL` | `INFO` | `DEBUG` shows every Nexus request |

The container starts as root only to prepare `DATA_DIR`, then runs as uid 10001.

Other commands: `docker compose run --rm jenkins-update-center generate` builds the site once and
exits with code 1 if a plugin could not be read; `... print-cert` prints the certificate.

## Upgrading from the earlier version

1. `git pull`, then `docker compose up -d --build`. Keep the same `update_center_data` volume:
   the service reuses `signing/update-center.key` and `signing/update-center.crt` from it, so the
   certificate Jenkins already trusts stays valid.
2. Set `UPDATE_CENTER_ID` only if you used a different id than `ohmvir-nexus` before.
3. If the site never worked in Jenkins before, do steps 3a to 3c.

## Troubleshooting

| What you see | Cause and fix |
| --- | --- |
| Jenkins: "Signature verification failed in update site 'ohmvir-nexus'" | Jenkins doesn't trust the certificate. Copy the current `update-center.crt` to `$JENKINS_HOME/update-center-rootCAs/` and restart Jenkins. Happens again if the `update_center_data` volume was recreated. |
| Service log: `Nexus asset search failed: HTTP 401` | Wrong `NEXUS_USER`/`NEXUS_PASS`. |
| Service log: `... HTTP 403` | The account lacks `nx-search-read` or read/browse on the repository, or Cloudflare Access refused the service token. |
| Service log: `... HTTP 404` | `NEXUS_URL` doesn't name an existing repository. |
| Service log: `returned text/html instead of JSON (is a login page in front of Nexus?)` | Cloudflare Access sent its login page. Check the service token and the Access policy. |
| Service log: `HTTP 302 to Cloudflare Access login at https://<team>.cloudflareaccess.com/...` | Cloudflare Access didn't accept the service token. Check that the token hasn't expired, that the Jenkins credentials `nexus-cf-access-client-id`/`-secret` hold that token's current ID and secret, and that the Nexus Access application has a policy whose **Action is Service Auth** (an Allow policy only lets browsers in) and that includes this token. Test from the Docker host: `curl -s -o /dev/null -w '%{http_code}\n' -H "CF-Access-Client-Id: $ID" -H "CF-Access-Client-Secret: $SECRET" https://nexus.example/service/rest/v1/status` prints `200` when the token works and `302` when it doesn't. |
| Service log: `HTTP 302 to <url>, a different origin` | Something redirects Nexus to another host or scheme, for example http to https. Put the final address in `NEXUS_URL`. |
| Service log: `Published 0 plugin(s)` | No `.hpi`/`.jpi` in that repository, or the account can't see them. |
| Jenkins log: `UnknownHostException` or timeouts for the site | `UPDATE_CENTER_URL` (download links) or `PRIVATE_UPDATE_SITE_URL` isn't reachable from Jenkins. |
| A new version doesn't show in Jenkins | Wait for the next sync, then press **Check now**. `curl <update-center>/update-center.actual.json` shows what is published. |
| "No such plugin" from a script | Use `/pluginManager/install` with `plugin.<name>.<site id>=on`, as above. |

## Security notes

- The signing key in `update_center_data/signing/` can sign metadata that Jenkins will trust,
  so protect it like a password and don't copy it elsewhere.
- Anyone who can reach this service can download the published plugins. Keep it on your private
  network, or put a reverse proxy in front that only allows Jenkins.

## Testing

- Unit tests (also run during `docker build`): `python3 -m unittest discover -s tests -t .`
  They include a byte-for-byte check of the JSON canonical form against the library Jenkins uses
  to verify signatures.
- End to end: `test/e2e/run-e2e.sh` starts a throwaway Nexus, this service and a Jenkins on
  127.0.0.1, then installs a plugin from Nexus, publishes a newer version with a new dependency,
  and checks that Jenkins updates both and runs the new version after a restart. Needs Docker with
  the compose plugin, `curl` and `python3`. `KEEP=1` leaves the containers running to look around.
