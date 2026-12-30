// SPDX-License-Identifier: Apache-2.0
// Capture the two tensors needed to fit LoRA on the last Qwen3 MLP down projection.
#include "llama.h"
#include "ggml-backend.h"

#include <algorithm>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

struct LayerFeatures {
    std::string gate_name;
    std::string residual_name;
    std::vector<float> gate;
    std::vector<float> residual;

    static bool capture(ggml_tensor *tensor, bool ask, void *user_data) {
        auto &self = *static_cast<LayerFeatures *>(user_data);
        bool gate = tensor->name == self.gate_name;
        bool residual = tensor->name == self.residual_name;
        if (ask) {
            return gate || residual;
        }
        if (gate || residual) {
            if (tensor->type != GGML_TYPE_F32 || !ggml_is_contiguous(tensor)) {
                return false;
            }
            auto &output = gate ? self.gate : self.residual;
            output.resize(ggml_nelements(tensor));
            ggml_backend_tensor_get(tensor, output.data(), 0, ggml_nbytes(tensor));
        }
        return true;
    }
};

int main(int argc, char **argv) try {
    if (argc != 5) {
        throw std::runtime_error("usage: bonsai_lora_features MODEL TOKEN_ROWS FEATURES THREADS");
    }
    const bool interactive = std::string(argv[2]) == "-" && std::string(argv[3]) == "-";
    std::ifstream input_file;
    std::ofstream output_file;
    if (!interactive) {
        input_file.open(argv[2]);
        output_file.open(argv[3], std::ios::binary);
        if (!input_file || !output_file) {
            throw std::runtime_error("cannot open token rows or feature output");
        }
    }
#ifdef _WIN32
    if (interactive) _setmode(_fileno(stdout), _O_BINARY);
#endif
    std::istream &input = interactive ? std::cin : input_file;
    std::ostream &output = interactive ? std::cout : output_file;
    ggml_backend_load_all();
    auto model_params = llama_model_default_params();
    model_params.n_gpu_layers = 0;
    auto *model = llama_model_load_from_file(argv[1], model_params);
    if (!model) {
        throw std::runtime_error("cannot load the GGUF model");
    }
    const std::string last = std::to_string(llama_model_n_layer(model) - 1);
    LayerFeatures features{"ffn_swiglu-" + last, "l_out-" + last, {}, {}};
    auto params = llama_context_default_params();
    params.n_ctx = 512;
    params.n_batch = params.n_ubatch = 512;
    params.n_threads = params.n_threads_batch = std::stoi(argv[4]);
    params.cb_eval = LayerFeatures::capture;
    params.cb_eval_user_data = &features;
    auto *ctx = llama_init_from_model(model, params);
    if (!ctx) {
        throw std::runtime_error("cannot initialize llama.cpp");
    }
    auto memory = llama_get_memory(ctx);
    auto batch = llama_batch_init(params.n_batch, 0, 1);
    std::vector<llama_token> previous;
    std::string line;
    unsigned rows = 0;
    const size_t width = llama_model_n_embd(model);
    while (std::getline(input, line)) {
        std::istringstream values(line);
        size_t first;
        if (!(values >> first)) {
            throw std::runtime_error("invalid feature row");
        }
        std::vector<llama_token> tokens;
        for (llama_token token; values >> token;) {
            tokens.push_back(token);
        }
        if (first >= tokens.size() || tokens.size() > params.n_ctx) {
            throw std::runtime_error("invalid feature row length");
        }
        auto mismatch = std::mismatch(tokens.begin(), tokens.end(), previous.begin(), previous.end());
        size_t reuse = std::min(first, static_cast<size_t>(mismatch.first - tokens.begin()));
        if (!llama_memory_seq_rm(memory, 0, static_cast<llama_pos>(reuse), -1)) {
            throw std::runtime_error("cannot reuse model prefix");
        }
        batch.n_tokens = static_cast<int32_t>(tokens.size() - reuse);
        for (size_t pos = reuse; pos < tokens.size(); ++pos) {
            size_t index = pos - reuse;
            batch.token[index] = tokens[pos];
            batch.pos[index] = static_cast<llama_pos>(pos);
            batch.n_seq_id[index] = 1;
            batch.seq_id[index][0] = 0;
            batch.logits[index] = pos >= first;
        }
        features.gate.clear();
        features.residual.clear();
        if (llama_decode(ctx, batch) != 0) {
            throw std::runtime_error("model decode failed");
        }
        llama_synchronize(ctx);
        const size_t count = tokens.size() - first;
        if (features.gate.empty() || features.gate.size() % count || features.residual.size() != count * width) {
            std::cerr << "Expected " << count << " rows, got " << features.gate.size()
                      << " gated elements and " << features.residual.size() << " residual elements.\n";
            throw std::runtime_error("last-layer feature count does not match the supervised tokens");
        }
        if (!interactive) {
            output.write(reinterpret_cast<const char *>(features.gate.data()), features.gate.size() * sizeof(float));
        }
        output.write(reinterpret_cast<const char *>(features.residual.data()), features.residual.size() * sizeof(float));
        if (interactive) output.flush();
        if (!output) {
            throw std::runtime_error("cannot write feature cache");
        }
        previous = std::move(tokens);
        if (++rows % 10 == 0) {
            std::cerr << "Cached " << rows << " conversations" << std::endl;
        }
    }
    llama_batch_free(batch);
    llama_free(ctx);
    llama_model_free(model);
    std::cerr << "Cached " << rows << " conversations" << std::endl;
    return 0;
} catch (const std::exception &error) {
    std::cerr << error.what() << '\n';
    return 1;
}
