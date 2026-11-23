# Use only built-in Connectors

ARR Orchestrator runs only built-in Connectors that the project maintains and distributes with the application image. It rejects third-party plugins because in-process code could access credentials and application data. A new ARR product requires a tested Connector and a new ARR Orchestrator release.
