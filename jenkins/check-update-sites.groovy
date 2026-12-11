// Paste into Manage Jenkins > Script Console to see whether every update site works.
// It refreshes each site now and prints what Jenkins got from it.
import jenkins.model.Jenkins

def jenkins = Jenkins.get()
def updateCenter = jenkins.updateCenter
println "Jenkins ${jenkins.version}"
updateCenter.sites.each { site ->
    def result
    try {
        result = site.updateDirectlyNow().kind.toString()
    } catch (Exception e) {
        result = "FAILED (${e.class.simpleName}: ${e.message})"
    }
    def data = site.data
    println "site '${site.id}' ${site.url}"
    println "    refresh: ${result} | plugins offered: ${data?.plugins?.size() ?: 0}"
}
def updates = updateCenter.updates
println "plugins with an update: ${updates.size()}"
updates.each { plugin ->
    def installed = jenkins.pluginManager.getPlugin(plugin.name)
    println "    ${plugin.name} ${installed?.version} -> ${plugin.version} (from '${plugin.sourceId}')"
}
