// Adds (or updates) the private Nexus update site next to Jenkins' default update site.
//
// Use it either way:
//  - Persistent: copy to $JENKINS_HOME/init.groovy.d/private-update-site.groovy and set
//    PRIVATE_UPDATE_SITE_URL (and optionally PRIVATE_UPDATE_SITE_ID) in Jenkins' environment.
//    It runs at every Jenkins start and only changes something when needed.
//  - One time: paste into Manage Jenkins > Script Console after editing the two defaults below.
//
// The private site is put FIRST in the list by default, for two reasons:
//  - "Check now" in the plugin manager refreshes sites in order and stops at the first one
//    that fails, so with the private site first it still refreshes when updates.jenkins.io
//    can't be reached.
//  - When both sites offer a plugin with the same name, Jenkins takes it from the first site,
//    so your private build of a plugin wins over the public one.
// Set PRIVATE_UPDATE_SITE_POSITION=last to keep the default site first instead.
//
// Jenkins also has to trust the site's signing certificate: copy update-center.crt
// from the update center to $JENKINS_HOME/update-center-rootCAs/ (see README.md).
import hudson.model.UpdateSite
import hudson.model.UpdateCenter
import jenkins.model.Jenkins

def siteId = System.getenv('PRIVATE_UPDATE_SITE_ID') ?: 'ohmvir-nexus'
def siteUrl = System.getenv('PRIVATE_UPDATE_SITE_URL') ?: ''   // e.g. http://jenkins-update-center/update-center.json
def putFirst = (System.getenv('PRIVATE_UPDATE_SITE_POSITION') ?: 'first').trim().toLowerCase() != 'last'

if (!siteUrl) {
    println "[private-update-site] PRIVATE_UPDATE_SITE_URL is not set; nothing to do"
    return
}
if (!siteUrl.endsWith('/update-center.json')) {
    siteUrl = siteUrl.replaceAll('/+$', '') + '/update-center.json'
}

def jenkins = Jenkins.get()
def updateCenter = jenkins.updateCenter
def sites = updateCenter.sites

if (updateCenter.getById(UpdateCenter.ID_DEFAULT) == null) {
    println "[private-update-site] note: the default Jenkins update site is not configured"
}

def existing = updateCenter.getById(siteId)
def wantedIndex = putFirst ? 0 : sites.size() - (existing != null ? 1 : 0)
if (existing != null && existing.url == siteUrl && sites.indexOf(existing) == wantedIndex) {
    println "[private-update-site] '${siteId}' already points at ${siteUrl}"
} else {
    // PersistedList has no add(index, item), so rebuild the list in the wanted order.
    def others = sites.toList().findAll { it.id != siteId }
    def site = (existing != null && existing.url == siteUrl) ? existing : new UpdateSite(siteId, siteUrl)
    sites.replaceBy(putFirst ? [site] + others : others + [site])
    updateCenter.save()
    println "[private-update-site] configured '${siteId}' -> ${siteUrl} (${putFirst ? 'first' : 'last'} of ${sites.size()} sites)"
}

def caDir = new File(jenkins.rootDir, 'update-center-rootCAs')
if (!caDir.isDirectory() || !caDir.listFiles().any { it.name.endsWith('.crt') || it.name.endsWith('.pem') }) {
    println "[private-update-site] WARNING: no certificate in ${caDir}; Jenkins will reject the '${siteId}' site's signature until update-center.crt is copied there"
}

// Fetch the metadata now instead of waiting for Jenkins' daily refresh.
try {
    def result = updateCenter.getById(siteId).updateDirectlyNow()
    println "[private-update-site] refresh of '${siteId}': ${result.kind}${result.message ? ' ' + result.message : ''}"
} catch (Exception e) {
    println "[private-update-site] could not refresh '${siteId}' yet: ${e}"
}
