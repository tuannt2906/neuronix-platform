# Server verification checklist

Facts and behaviours that cannot be verified on a developer machine (no GPU, no Kubernetes cluster, no external services). The code treats each as configuration or an adapter constant under a test; verify the item on the target server and tick it off. **Items marked GPU or cluster are required before claiming the matching Definition-of-Done item.**

## Phase 2: model management

| # | Item | How to verify | Status |
|---|---|---|---|
| 2.1 | Presigned multipart upload against **your** S3 server (CORS, part size minimum, host binding) | Upload a 200 MB file from a client outside the network through the API; check the object size. Set `storage.public_endpoint_url` to the client-facing address | RustFS verified locally |
| 2.2 | Hugging Face listing and download (`/api/models/{repo}/tree/{rev}?recursive=true`, `lfs.oid`, `lfs.size`, `/{repo}/resolve/{rev}/{path}`) | Import a small public repo and a gated repo (set `hub.token_ref`); compare sizes and checksums | Listing documented; LFS fields and resolve URL **unverified** |
| 2.3 | MLflow Model Registry REST (`registered-models/create`, `model-versions/create`) | Set `registry.backend: mlflow`, upload a model, check MLflow lists `<project>.<model>` with the S3 source | Request fields documented; **unverified** against a live server |
| 2.4 | `NEURONIX_API_KEY_PEPPER` is a strong random secret and identical on api and worker replicas | `neuronix bootstrap-admin` on one pod, authenticate through another | pending |

(Later phases append their own sections.)
