# Serves the d3-mini decision model (System One API) with the model's own d3_server.py.
# The vLLM image is used only as a source of a CUDA PyTorch build that supports the DGX Spark
# (GB10); d3-mini needs transformers 5.17.0, which is newer than the one in that image.
ARG BASE_IMAGE=vllm/vllm-openai:v0.27.1
FROM ${BASE_IMAGE}

# --no-deps keeps the image's tested torch/triton build; tokenizers is the one dependency that must move with transformers.
RUN pip install --no-cache-dir --no-deps transformers==5.17.0 "tokenizers>=0.23.1,<0.24.0" flash-linear-attention==0.5.2

COPY start.sh /start.sh
ENTRYPOINT ["/bin/bash", "/start.sh"]
