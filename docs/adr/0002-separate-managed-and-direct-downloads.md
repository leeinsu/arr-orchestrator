# Separate managed and direct downloads

ARR Orchestrator supports managed downloads and direct downloads as separate routes.

A managed download starts with a Prowlarr release candidate.
The selected ARR Connector parses the release title through the ARR API.
It uses parsed fields to perform an ARR metadata lookup.
It uses the original Prowlarr query when parsing produces no useful lookup term.
The administrator confirms the content match before registration.
Parser output never identifies canonical content by itself.
The ARR instance then submits the release to its configured download client.
The ARR instance owns queue tracking and completed download import.

If the selected ARR cannot manage the release, the administrator can confirm a fallback direct download.
Prowlarr then submits the release to its configured download client.
This route does not guarantee ARR queue tracking or completed download import.
Prowlarr owns download client selection, protocol routing, priority, and category settings.
ARR Orchestrator does not copy or override these settings.
It blocks submission when Prowlarr has no compatible enabled download client.
Each Prowlarr download client must define a dedicated direct download category.
ARR Orchestrator checks category conflicts without changing external settings.
It compares each direct download category with every managed ARR download category.
It blocks direct downloads when any category conflicts.
Category comparison ignores surrounding whitespace and letter case.

Fallback direct download is available only after a definitive route failure.
Definitive failures include no metadata match, rejected candidates, policy rejection, and unsupported submission.
Timeouts, connection failures, authentication failures, and invalid responses are indeterminate failures.
An indeterminate failure permits retry but does not permit fallback direct download.

The administrator can also select the direct download route before searching.
This route does not perform ARR classification, matching, or registration.

A managed release search uses the selected Connector's standard Prowlarr categories.
The administrator can restrict indexers but cannot override these categories.
A direct release search allows optional Prowlarr category and indexer filters.
An unfiltered direct search queries all available categories and indexers.

ARR Orchestrator does not submit a release directly to a download client.
It delegates submission to the selected ARR instance or Prowlarr.
