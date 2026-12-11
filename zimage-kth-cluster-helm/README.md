# Z-Image-Turbo on the KTH cluster (vLLM-Omni)

Helm chart serving the [Tongyi-MAI/Z-Image-Turbo](https://huggingface.co/Tongyi-MAI/Z-Image-Turbo)
text-to-image model with [vLLM-Omni](https://github.com/vllm-project/vllm-omni) on one
NVIDIA A40, exposed through Gateway API.

## Resources

| Kind | Purpose |
| --- | --- |
| Deployment | `vllm serve Tongyi-MAI/Z-Image-Turbo --omni` on port 8091, `Recreate` strategy. |
| PersistentVolumeClaim | Hugging Face cache (model is ~33 GB); kept on `helm uninstall`. |
| Service | ClusterIP `z-image-turbo:8091`. |
| HTTPRoute / ListenerSet | Exposes only `/v1/images/generations` through `gateway/default`; cert-manager issues TLS. |
| SnippetsFilter | NGINX allowlist on the route; only `gateway.allowedSourceRanges` (pod CIDR) pass, others get 403. |
| ServiceAccount | Dedicated account without API token mount. |
| NetworkPolicy | Pod ingress only from the `gateway` namespace and the release namespace. |

## GPU allocation

Follows the cluster GPU Pod template: a `nvidia.com/gpu: 1` limit and a toleration
for the `nvidia.com/gpu` `NoSchedule` taint. The model peaks at about 25 GB VRAM
(about 20 GB with `model.quantization: fp8`), so the pod selects the full 48 GB A40
profile with `nvidia.com/gpu.product: NVIDIA-A40-48C`. The `NVIDIA-A40-16C` vGPU nodes
are too small. Check available labels with:

```sh
kubectl get nodes -L nvidia.com/gpu.product,nvidia.com/gpu.memory
```

## Install

Create the API key Secret first. The chart refuses to render without
`apiKey.existingSecret`, because the route is public.

```sh
kubectl create namespace z-image
kubectl -n z-image create secret generic z-image-turbo-api-key \
  --from-literal=api-key="$(openssl rand -hex 32)"

helm upgrade --install z-image ./zimage-kth-cluster-helm --namespace z-image
```

The first start downloads the weights; the startup probe allows 30 minutes.

## Configuration

| Value | Default | Notes |
| --- | --- | --- |
| `image.tag` | `v0.34.0` | `vllm/vllm-omni` release. |
| `model.servedName` | `z-image-turbo` | Name clients send as `model`. |
| `model.revision` | pinned commit | Hugging Face commit of the weights. |
| `model.quantization` | `""` | `fp8` lowers VRAM and latency. |
| `model.cacheBackend` | `""` | `tea_cache` or `cache_dit`. |
| `model.vaeSlicingTiling` | `false` | Enable if VAE decoding runs out of memory. |
| `gpu.nodeSelector` | `NVIDIA-A40-48C` | Target GPU profile. |
| `gateway.hostnames` | dev hostname | Hostnames attached to the HTTPRoute. |
| `gateway.listeners` | dev hostname | Hostnames needing their own HTTPS listener; empty for hostnames the shared Gateway already serves. |
| `gateway.paths` | `Exact /v1/images/generations` | Paths routed through the Gateway; others return 404. |
| `gateway.allowedSourceRanges` | `10.42.0.0/16`, `130.237.0.0/16` | Client CIDRs allowed through the Gateway; empty allows all. |
| `gateway.timeouts.request` | `""` | Ignored by NGINX Gateway Fabric (`UnsupportedField`); leave empty there. |
| `networkPolicy.enabled` | `true` | Pod ingress from `networkPolicy.allowedNamespaces` and the release namespace. |

## Access restriction

The public hostname only serves `/v1/images/generations`, and only to clients in
the cluster network. The Gateway Service uses `externalTrafficPolicy: Local`, so NGINX
sees real client IPs, and in-cluster pods calling the public hostname arrive from the
pod CIDR (`10.42.0.0/16` on scilifelab-1-dev). Pods in other clusters, such as Open
WebUI on scilifelab-2-prod, are source-NATed to their node IP, so the allowlist also
admits the KTH Rancher node network `130.237.0.0/16`. Requests
from elsewhere get 403. Pods
outside the Gateway and release namespaces cannot reach the Service directly, and the
API key is still required.

## Usage

Authentication uses the upstream vLLM `VLLM_API_KEY` middleware: `/v1/*` requires the
bearer token and `/health` stays open for probes. Turbo uses 9 steps (8 DiT forwards)
and guidance 0.

```sh
curl -s https://z-image.scilifelab-1-dev.sys.kth.se/v1/images/generations \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "z-image-turbo", "prompt": "A red fox in fresh snow, photo",
       "size": "1024x1024", "num_inference_steps": 9, "guidance_scale": 0, "seed": 42}' \
  | jq -r '.data[0].b64_json' | base64 -d > fox.png
```

Run this from a pod in the cluster; elsewhere the Gateway answers 403. Only the image
generation endpoint is routed; use the Service directly for others such as `/health`.

## Validation

```sh
helm lint ./zimage-kth-cluster-helm
helm template z-image ./zimage-kth-cluster-helm --namespace z-image
```
