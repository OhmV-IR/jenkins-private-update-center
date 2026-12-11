#!/bin/sh
# Builds a tiny but real Jenkins plugin (.hpi) plus a matching .pom, without Maven,
# using only the jars inside the Jenkins image. Run inside jenkins/jenkins:<tag>:
#   build-demo-plugin.sh <artifactId> <version> <outdir> [Plugin-Dependencies]
# The plugin adds a page at $JENKINS_URL/<artifactId>/ that prints its version.
set -eu
ARTIFACT="$1"; VERSION="$2"; OUT="$3"; DEPS="${4:-}"
GROUP=io.ohmvir.jenkins
WORK="$(mktemp -d)"
mkdir -p "$WORK/war" "$WORK/src" "$WORK/classes" "$WORK/hpi/META-INF" "$WORK/hpi/WEB-INF/lib" "$OUT"
cd "$WORK/war" && jar xf /usr/share/jenkins/jenkins.war WEB-INF/lib
CP="$(ls "$WORK"/war/WEB-INF/lib/*.jar | tr '\n' ':')"
CLASS="$(echo "$ARTIFACT" | sed -E 's/(^|-)([a-z])/\U\2/g')Action"
PKG="io.ohmvir.demo.$(echo "$ARTIFACT" | tr -c 'a-z0-9\n' '_')"
mkdir -p "$WORK/src/$(echo "$PKG" | tr . /)"
cat > "$WORK/src/$(echo "$PKG" | tr . /)/$CLASS.java" <<JAVA
package $PKG;

import hudson.Extension;
import hudson.model.RootAction;
import org.kohsuke.stapler.HttpResponse;
import org.kohsuke.stapler.HttpResponses;
import org.kohsuke.stapler.verb.GET;

@Extension
public class $CLASS implements RootAction {
    public String getIconFileName() { return null; }
    public String getDisplayName() { return "$ARTIFACT"; }
    public String getUrlName() { return "$ARTIFACT"; }
    @GET
    public HttpResponse doIndex() { return HttpResponses.text("$ARTIFACT $VERSION is running\n"); }
}
JAVA
javac -q -nowarn -proc:full -cp "$CP" -processorpath "$CP" -d "$WORK/classes" $(find "$WORK/src" -name '*.java') 2>/dev/null \
  || javac -nowarn -cp "$CP" -processorpath "$CP" -d "$WORK/classes" $(find "$WORK/src" -name '*.java')
(cd "$WORK/classes" && jar cf "$WORK/hpi/WEB-INF/lib/$ARTIFACT.jar" .)
{
  echo "Manifest-Version: 1.0"
  echo "Group-Id: $GROUP"
  echo "Artifact-Id: $ARTIFACT"
  echo "Short-Name: $ARTIFACT"
  echo "Extension-Name: $ARTIFACT"
  echo "Long-Name: Demo plugin $ARTIFACT"
  echo "Plugin-Version: $VERSION"
  echo "Jenkins-Version: 2.479.3"
  echo "Minimum-Java-Version: 17"
  echo "Url: https://github.com/OhmV-IR/jenkins-private-update-center"
  echo "Plugin-Developers: Ohm:ohmvir:"
  [ -z "$DEPS" ] || echo "Plugin-Dependencies: $DEPS"
} > "$WORK/hpi/META-INF/MANIFEST.MF"
(cd "$WORK/hpi" && jar cfm "$OUT/$ARTIFACT-$VERSION.hpi" META-INF/MANIFEST.MF WEB-INF)
cat > "$OUT/$ARTIFACT-$VERSION.pom" <<POM
<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>$GROUP</groupId>
  <artifactId>$ARTIFACT</artifactId>
  <version>$VERSION</version>
  <packaging>hpi</packaging>
  <name>Demo plugin $ARTIFACT</name>
  <description>Demo plugin published to Nexus to test the private update center.</description>
</project>
POM
unzip -l "$OUT/$ARTIFACT-$VERSION.hpi" | grep -E 'annotations|\.jar|MANIFEST' >&2
rm -rf "$WORK"
