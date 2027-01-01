// SPDX-License-Identifier: Apache-2.0
// Cache the frozen prefix of Qwen3 for differentiable training of its final two blocks.
#include "llama.h"
#include "ggml-backend.h"
#include <algorithm>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

struct Features {
    std::string name;
    std::vector<float> data;
    static bool capture(ggml_tensor *tensor, bool ask, void *opaque) {
        auto &self = *static_cast<Features *>(opaque);
        if (ask) return self.name == tensor->name;
        if (self.name != tensor->name) return true;
        if (tensor->type != GGML_TYPE_F32 || !ggml_is_contiguous(tensor)) return false;
        self.data.resize(ggml_nelements(tensor));
        ggml_backend_tensor_get(tensor, self.data.data(), 0, ggml_nbytes(tensor));
        return true;
    }
};

int main(int argc, char **argv) try {
    if (argc != 5) throw std::runtime_error("usage: decoder_features MODEL ROWS OUTPUT THREADS");
    std::ifstream in(argv[2]);
    std::ofstream out(argv[3], std::ios::binary);
    if (!in || !out) throw std::runtime_error("cannot open cache files");
    ggml_backend_load_all();
    auto model_params = llama_model_default_params();
    model_params.n_gpu_layers = 0;
    auto *model = llama_model_load_from_file(argv[1], model_params);
    if (!model) throw std::runtime_error("cannot load model");
    const size_t width = llama_model_n_embd(model);
    Features features{"l_out-" + std::to_string(llama_model_n_layer(model)-3), {}};
    auto params = llama_context_default_params();
    params.n_ctx = params.n_batch = params.n_ubatch = 128;
    params.n_threads = params.n_threads_batch = std::stoi(argv[4]);
    params.cb_eval = Features::capture;
    params.cb_eval_user_data = &features;
    auto *ctx = llama_init_from_model(model, params);
    if (!ctx) throw std::runtime_error("cannot initialize context");
    auto memory = llama_get_memory(ctx);
    auto batch = llama_batch_init(params.n_batch, 0, 1);
    std::vector<llama_token> previous;
    std::vector<float> previous_features;
    std::string line;
    size_t rows = 0, decoded = 0;
    while (std::getline(in, line)) {
        std::istringstream values(line);
        size_t first;
        if (!(values >> first)) throw std::runtime_error("invalid row");
        std::vector<llama_token> ids;
        for (llama_token t; values >> t;) ids.push_back(t);
        if (first >= ids.size() || ids.size() > 128) throw std::runtime_error("invalid context length");
        const auto mismatch = std::mismatch(ids.begin(), ids.end(), previous.begin(), previous.end());
        const size_t reuse = std::min(first, static_cast<size_t>(mismatch.first - ids.begin()));
        if (!llama_memory_seq_rm(memory, 0, static_cast<llama_pos>(reuse), -1))
            throw std::runtime_error("cannot reuse prefix");
        batch.n_tokens = static_cast<int32_t>(ids.size() - reuse);
        for (size_t p = reuse; p < ids.size(); ++p) {
            const size_t i = p - reuse;
            batch.token[i] = ids[p];
            batch.pos[i] = static_cast<llama_pos>(p);
            batch.n_seq_id[i] = 1;
            batch.seq_id[i][0] = 0;
            batch.logits[i] = p == ids.size()-1;
        }
        features.data.clear();
        if (llama_decode(ctx, batch) != 0) throw std::runtime_error("model decode failed");
        llama_synchronize(ctx);
        if (features.data.size() != (ids.size()-reuse)*width)
            throw std::runtime_error("frozen prefix feature shape mismatch");
        previous_features.resize(reuse*width);
        previous_features.insert(previous_features.end(), features.data.begin(), features.data.end());
        out.write(reinterpret_cast<const char *>(previous_features.data()), previous_features.size()*sizeof(float));
        if (!out) throw std::runtime_error("cannot write cache");
        previous = std::move(ids);
        decoded += batch.n_tokens;
        if (++rows % 25 == 0) std::cerr << "Cached " << rows << " rows, " << decoded << " evaluated tokens\n";
    }
    llama_batch_free(batch);
    llama_free(ctx);
    llama_model_free(model);
    std::cerr << "Cached " << rows << " rows, " << decoded << " evaluated tokens\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
