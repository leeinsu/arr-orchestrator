# ARR Orchestrator

This glossary defines the domain terms for ARR Orchestrator.

## Language

**Connector**:
Code that implements the API contract for one ARR product type.
_Avoid_: Adapter, integration

**ARR instance**:
A configured connection to one deployed ARR server through a Connector.
_Avoid_: Server, service, connection

**Connector title**:
The ARR product name that a built-in Connector defines, such as Radarr.
_Avoid_: Category, type name

**ARR instance alias**:
An administrator-defined display name that distinguishes an ARR instance.
The alias is editable and is not the instance identifier.
Every ARR instance must have an alias.
Aliases must be unique within one Connector after case folding and whitespace trimming.
_Avoid_: Instance ID, Connector title

**ARR instance label**:
A user interface label that combines the Connector title and ARR instance alias.
Example: `Radarr · 4K Movies`.
_Avoid_: Alias, title

**Search target**:
The ARR instance that the administrator selects before content lookup.
The system registers a selected result only with this ARR instance.
The search target list excludes disabled ARR instances.
The list shows an unavailable ARR instance but prevents its selection.
_Avoid_: Category, search provider

**Managed release search**:
A Prowlarr search that uses the selected Connector's standard media categories.
The administrator can restrict indexers but cannot override these categories.
_Avoid_: Direct release search, content lookup

**Direct release search**:
A Prowlarr search that does not use ARR classification.
The administrator can select categories and indexers or search all available sources.
_Avoid_: Managed release search, content lookup

**Built-in Connector**:
A Connector that ARR Orchestrator maintains and distributes within its application image.
_Avoid_: Internal plugin, bundled plugin

**Administrator**:
The single person who configures and operates one ARR Orchestrator deployment.
_Avoid_: User, operator

**Content registration**:
A request to add one identified media entity to an ARR instance. It does not select or download a specific release.
_Avoid_: Download, grab, import

**ARR registration setting**:
A root folder or quality profile that an ARR instance owns and manages.
ARR Orchestrator retrieves these settings during content registration.
It does not create, change, delete, or retain a default copy of these settings.
_Avoid_: Orchestrator default, synchronized setting

**Monitored content**:
Content that an ARR instance tracks for matching releases after registration.
Content registration always enables monitoring.
Monitoring does not start an immediate search.
Sonarr registration monitors all seasons and episodes.
_Avoid_: Immediate search, automatic download

**Immediate search**:
An optional ARR search that starts directly after content registration.
The administrator must enable it in the registration confirmation.
_Avoid_: Monitoring, content lookup

**Release candidate**:
A Prowlarr search result that has not entered a download client.
The browser receives an opaque candidate identifier and safe display fields.
Sensitive submission fields remain on the server.
_Avoid_: Content candidate, queued download

**Release title parsing**:
An advisory analysis that the selected ARR instance performs on a release title.
It can supply a title, year, quality, season, episode, or source identifier hint.
It does not identify canonical content or approve a download.
_Avoid_: Content lookup, content match

**Pending download request**:
An internal request that waits for route selection and validation.
It does not represent an item in a download client.
_Avoid_: Download queue item, release candidate

**Submission queue**:
A durable SQLite queue that stores confirmed requests before external submission.
A single internal worker submits each job to an ARR instance or Prowlarr.
Sensitive submission fields remain encrypted until the request reaches a terminal state.
_Avoid_: Download client queue, confirmation workflow

**Application master key**:
An external secret that encrypts service credentials and sensitive submission fields.
A Docker Secret file supplies the key.
The application does not store or generate this key.
_Avoid_: Administrator password, API key

**Encrypted field**:
An AES-256-GCM envelope with a format version, nonce, ciphertext, and authentication tag.
Its authenticated data binds the value to its table, row, and field.
_Avoid_: Hash, encoded value

**Submission unknown**:
A request state that follows a lost or invalid response during external submission.
The system cannot prove whether the external service accepted the request.
This state blocks automatic retry and direct download fallback.
_Avoid_: Submission failure, queued request

**Submission reconciliation**:
A read-only check for a release fingerprint in the submission owner's queue and history.
The submission owner is the selected ARR instance or Prowlarr.
The check does not connect directly to a download client.
_Avoid_: Resubmission, download client polling

**Managed download**:
A download that a selected ARR instance submits and manages after content matching.
The ARR instance owns queue tracking and completed download import.
_Avoid_: Direct download, Prowlarr download

**Direct download**:
A download that Prowlarr submits without ARR content matching.
Prowlarr selects the download client and category from its configuration.
No ARR instance guarantees queue tracking or completed download import.
_Avoid_: Managed download, content registration

**Direct download category**:
A non-empty download client category that Prowlarr uses only for direct downloads.
It must be globally distinct from every managed ARR download category.
Category comparison ignores surrounding whitespace and letter case.
_Avoid_: ARR category, media type

**Fallback direct download**:
A direct download that requires confirmation after the selected ARR cannot manage a release candidate.
It is available only after a definitive route failure.
_Avoid_: Managed download, automatic fallback

**Definitive route failure**:
A result that proves the selected ARR cannot manage the release candidate.
Examples include no metadata match, a rejected match, a policy rejection, or unsupported release submission.
_Avoid_: Indeterminate route failure, connection failure

**Indeterminate route failure**:
A failure that does not prove whether release submission occurred.
Examples include a timeout, connection loss, authentication failure, or invalid response.
It permits retry but does not permit fallback direct download.
_Avoid_: Definitive route failure, policy rejection

**Prowlarr Application**:
A Prowlarr configuration that synchronizes selected indexers with one ARR instance.
_Avoid_: Prowlarr link, application connection
