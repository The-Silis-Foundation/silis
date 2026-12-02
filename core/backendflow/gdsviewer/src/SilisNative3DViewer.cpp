#include "SilisNative3DViewer.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <numeric>

static const char* VERT_SHADER = R"(
#version 330 core
layout(location = 0) in vec3 aPos;
layout(location = 1) in vec3 aNormal;
layout(location = 2) in vec2 aUV;
layout(location = 3) in vec4 aInstRect; // x, y, w, h

uniform mat4 uMVP;
uniform float uZMin;
uniform float uZMax;
uniform float uZScale;
uniform float uWorldPerPx;

out vec3 vNormal;
out vec2 vUV;
out vec3 vWorldPos;

void main() {
    float z0 = uZMin * uZScale;
    float z1 = uZMax * uZScale;
    float rw = aInstRect.z;
    float rh = aInstRect.w;
    float cx = aInstRect.x + 0.5 * rw;
    float cy = aInstRect.y + 0.5 * rh;
    float cz = 0.5 * (z0 + z1);

    // Prevent sub-pixel thin power rails / straps from vanishing between raster pixel centers
    vec4 clipC = uMVP * vec4(cx, cy, cz, 1.0);
    float world_px = max(0.0, clipC.w) * uWorldPerPx;
    if (max(rw, rh) >= 2.5 * world_px) {
        float min_thick = 1.05 * world_px;
        rw = max(rw, min_thick);
        rh = max(rh, min_thick);
    }

    vec3 worldPos = vec3(
        (cx - 0.5 * rw) + aPos.x * rw,
        (cy - 0.5 * rh) + aPos.y * rh,
        mix(z0, z1, aPos.z)
    );
    vNormal = aNormal;
    vUV = aUV;
    vWorldPos = worldPos;
    gl_Position = uMVP * vec4(worldPos, 1.0);
}
)";

static const char* FRAG_SHADER = R"(
#version 330 core
in vec3 vNormal;
in vec2 vUV;
in vec3 vWorldPos;

uniform vec4 uColor;
uniform float uClipZ;
uniform vec3 uEyePos;
uniform float uDetailFade;

out vec4 FragColor;

void main() {
    if (vWorldPos.z > uClipZ) {
        discard;
    }
    vec3 N = normalize(vNormal);
    vec3 L = normalize(vec3(0.45, 0.35, 0.82));
    float diff = max(dot(N, L), 0.0);
    float hemi = 0.5 + 0.5 * N.z;

    vec3 base_lit = uColor.rgb * (0.33 + 0.57 * diff + 0.17 * hemi);
    if (uDetailFade <= 0.001) {
        FragColor = vec4(base_lit, uColor.a);
        return;
    }

    vec3 V = normalize(uEyePos - vWorldPos);
    vec3 H = normalize(L + V);
    float spec = pow(max(dot(N, H), 0.0), 16.0) * 0.45;
    float fresnel = pow(1.0 - max(dot(N, V), 0.0), 3.0) * 0.18;
    float grain = sin(vWorldPos.x * 12.0) * sin(vWorldPos.y * 12.0) * 0.025;

    vec3 detail_lit = uColor.rgb * (0.33 + 0.57 * diff + 0.17 * hemi + grain) + vec3(spec + fresnel);
    vec2 edge = min(vUV, 1.0 - vUV);
    float min_e = min(edge.x, edge.y);
    float rim = smoothstep(0.0, 0.035, min_e);
    detail_lit *= mix(0.76, 1.0, rim);

    vec3 lit = mix(base_lit, detail_lit, uDetailFade);
    FragColor = vec4(lit, uColor.a);
}
)";

SilisNative3DViewer::SilisNative3DViewer(uintptr_t parent_ptr)
    : QOpenGLWidget(reinterpret_cast<QWidget*>(parent_ptr)) {
    setFocusPolicy(Qt::StrongFocus);
    m_fly_timer = new QTimer(this);
    m_fly_timer->setInterval(16);
    connect(m_fly_timer, &QTimer::timeout, this, &SilisNative3DViewer::tickCamera);

    m_settle_timer = new QTimer(this);
    m_settle_timer->setSingleShot(true);
    m_settle_timer->setInterval(140);
    connect(m_settle_timer, &QTimer::timeout, this, &SilisNative3DViewer::onInteractionSettled);
}

SilisNative3DViewer::~SilisNative3DViewer() {
    if (m_gl_ready && context()) {
        makeCurrent();
        for (auto& b : m_batches) {
            for (auto& t : b.tiles) {
                if (t.instance_vbo) {
                    glDeleteBuffers(1, &t.instance_vbo);
                    t.instance_vbo = 0;
                }
            }
        }
        delete m_program;
        m_program = nullptr;
        m_vao.destroy();
        m_cube_vbo.destroy();
        m_cube_ebo.destroy();
        doneCurrent();
    } else {
        delete m_program;
        m_program = nullptr;
    }
}

void SilisNative3DViewer::releaseLayerVBOs(Layer3DBatch& b) {
    if (m_gl_ready && context()) {
        makeCurrent();
        for (auto& t : b.tiles) {
            if (t.instance_vbo) {
                glDeleteBuffers(1, &t.instance_vbo);
                t.instance_vbo = 0;
            }
        }
        doneCurrent();
    }
    b.tiles.clear();
    b.total_instances = 0;
}

uintptr_t SilisNative3DViewer::getPtr() const {
    return reinterpret_cast<uintptr_t>(static_cast<const QWidget*>(this));
}

void SilisNative3DViewer::clear() {
    if (m_gl_ready && context()) {
        makeCurrent();
        for (auto& b : m_batches) {
            for (auto& t : b.tiles) {
                if (t.instance_vbo) {
                    glDeleteBuffers(1, &t.instance_vbo);
                    t.instance_vbo = 0;
                }
            }
        }
        doneCurrent();
    }
    m_batches.clear();
    m_batch_map.clear();
    m_max_z_stack = 15.0f;
    update();
}

void SilisNative3DViewer::setBounds(float min_x, float min_y, float max_x, float max_y) {
    m_min_x = min_x;
    m_min_y = min_y;
    m_max_x = max_x;
    m_max_y = max_y;
    float w = std::max(1.0f, max_x - min_x);
    float h = std::max(1.0f, max_y - min_y);
    float sub_box[4] = {min_x, min_y, w, h};
    // Keep top at -0.05 to avoid Z-fighting with diff (z_min = 0.0)
    setLayerPacked("substrate", sub_box, 1, -1.5f, -0.05f, 0.14f, 0.16f, 0.20f, 1.0f);
    fitInView();
}

void SilisNative3DViewer::setLayerData(
    const std::string& name,
    const std::vector<float>& x,
    const std::vector<float>& y,
    const std::vector<float>& w,
    const std::vector<float>& h,
    float z_min,
    float z_max,
    float r, float g, float b, float a
) {
    size_t n = std::min({x.size(), y.size(), w.size(), h.size()});
    std::vector<float> packed(n * 4);
    for (size_t i = 0; i < n; ++i) {
        packed[i * 4 + 0] = x[i];
        packed[i * 4 + 1] = y[i];
        packed[i * 4 + 2] = w[i];
        packed[i * 4 + 3] = h[i];
    }
    setLayerPacked(name, packed.data(), n, z_min, z_max, r, g, b, a);
}

void SilisNative3DViewer::setLayerPacked(
    const std::string& name,
    const float* xywh_data,
    size_t count,
    float z_min,
    float z_max,
    float r, float g, float b, float a
) {
    size_t idx = 0;
    auto it = m_batch_map.find(name);
    if (it == m_batch_map.end()) {
        idx = m_batches.size();
        m_batches.emplace_back();
        m_batch_map[name] = idx;
    } else {
        idx = it->second;
    }
    Layer3DBatch& batch = m_batches[idx];
    releaseLayerVBOs(batch);
    batch.name = name;
    batch.z_min = z_min;
    batch.z_max = z_max;
    batch.color = QVector4D(r, g, b, a);
    batch.total_instances = count;
    batch.dirty = true;
    m_max_z_stack = std::max(m_max_z_stack, z_max);

    if (count == 0 || !xywh_data) {
        update();
        return;
    }

    // Compute layer extent cleanly for spatial tile partitioning
    float lmin_x = 1e30f, lmin_y = 1e30f;
    float lmax_x = -1e30f, lmax_y = -1e30f;
    for (size_t i = 0; i < count; ++i) {
        float x0 = xywh_data[i * 4 + 0];
        float y0 = xywh_data[i * 4 + 1];
        float bw = xywh_data[i * 4 + 2];
        float bh = xywh_data[i * 4 + 3];
        if (bw <= 0.0f || bh <= 0.0f) continue;
        lmin_x = std::min(lmin_x, x0);
        lmin_y = std::min(lmin_y, y0);
        lmax_x = std::max(lmax_x, x0 + bw);
        lmax_y = std::max(lmax_y, y0 + bh);
    }

    const int grid_n = (count <= 4096) ? 1 : (count <= 65536 ? 6 : 16);
    const int num_tiles = grid_n * grid_n;
    float span_x = std::max(1e-3f, lmax_x - lmin_x);
    float span_y = std::max(1e-3f, lmax_y - lmin_y);

    std::vector<std::vector<size_t>> tile_indices(num_tiles);
    size_t reserve_hint = std::max<size_t>(16, count / num_tiles + 8);
    if (grid_n > 1) {
        for (auto& v : tile_indices) v.reserve(reserve_hint);
    } else {
        tile_indices[0].reserve(count);
    }

    for (size_t i = 0; i < count; ++i) {
        float bw = xywh_data[i * 4 + 2];
        float bh = xywh_data[i * 4 + 3];
        if (bw <= 0.0f || bh <= 0.0f) continue;
        if (grid_n == 1) {
            tile_indices[0].push_back(i);
            continue;
        }
        float cx = xywh_data[i * 4 + 0] + 0.5f * bw;
        float cy = xywh_data[i * 4 + 1] + 0.5f * bh;
        int tx = std::clamp(static_cast<int>(((cx - lmin_x) / span_x) * grid_n), 0, grid_n - 1);
        int ty = std::clamp(static_cast<int>(((cy - lmin_y) / span_y) * grid_n), 0, grid_n - 1);
        tile_indices[ty * grid_n + tx].push_back(i);
    }

    batch.tiles.reserve(num_tiles);
    for (int tid = 0; tid < num_tiles; ++tid) {
        auto& ids = tile_indices[tid];
        if (ids.empty()) continue;

        // Sort tile instances descending by max(w, h); break ties with a deterministic spatial mix
        // so smooth LOD thinning distributes uniformly across equal-pitch stdcell features.
        std::sort(ids.begin(), ids.end(), [&](size_t a_idx, size_t b_idx) {
            float sa = std::max(xywh_data[a_idx * 4 + 2], xywh_data[a_idx * 4 + 3]);
            float sb = std::max(xywh_data[b_idx * 4 + 2], xywh_data[b_idx * 4 + 3]);
            if (std::abs(sa - sb) > 1e-4f) return sa > sb;
            uint32_t ha = static_cast<uint32_t>(a_idx) * 2654435761u;
            uint32_t hb = static_cast<uint32_t>(b_idx) * 2654435761u;
            ha ^= ha >> 16;
            hb ^= hb >> 16;
            return ha < hb;
        });

        Tile3DChunk chunk;
        chunk.instance_count = ids.size();
        chunk.instances.resize(ids.size() * 4);
        chunk.spans.resize(ids.size());
        float tmin_x = 1e30f, tmin_y = 1e30f;
        float tmax_x = -1e30f, tmax_y = -1e30f;

        for (size_t k = 0; k < ids.size(); ++k) {
            size_t src = ids[k];
            float x0 = xywh_data[src * 4 + 0];
            float y0 = xywh_data[src * 4 + 1];
            float bw = xywh_data[src * 4 + 2];
            float bh = xywh_data[src * 4 + 3];
            chunk.instances[k * 4 + 0] = x0;
            chunk.instances[k * 4 + 1] = y0;
            chunk.instances[k * 4 + 2] = bw;
            chunk.instances[k * 4 + 3] = bh;
            chunk.spans[k] = std::max(bw, bh);
            tmin_x = std::min(tmin_x, x0);
            tmin_y = std::min(tmin_y, y0);
            tmax_x = std::max(tmax_x, x0 + bw);
            tmax_y = std::max(tmax_y, y0 + bh);
        }
        chunk.min_x = tmin_x;
        chunk.min_y = tmin_y;
        chunk.max_x = tmax_x;
        chunk.max_y = tmax_y;
        batch.tiles.push_back(std::move(chunk));
    }

    update();
}

void SilisNative3DViewer::setLayerVisible(const std::string& name, bool visible) {
    auto it = m_batch_map.find(name);
    if (it != m_batch_map.end()) {
        m_batches[it->second].visible = visible;
        update();
    }
}

void SilisNative3DViewer::setZScale(float scale) {
    m_z_scale = std::max(0.1f, scale);
    update();
}

void SilisNative3DViewer::setClipZ(float max_z) {
    m_clip_z = max_z;
    update();
}

void SilisNative3DViewer::setTranslucent(bool enabled) {
    m_translucent = enabled;
    update();
}

void SilisNative3DViewer::setCameraPreset(const std::string& preset) {
    if (preset == "top") {
        m_yaw = 0.0f;
        m_pitch = 89.0f;
    } else if (preset == "front") {
        m_yaw = 0.0f;
        m_pitch = 5.0f;
    } else {
        m_yaw = 45.0f;
        m_pitch = 35.0f;
    }
    update();
}

void SilisNative3DViewer::fitInView() {
    float cx = 0.5f * (m_min_x + m_max_x);
    float cy = 0.5f * (m_min_y + m_max_y);
    float span = std::max(m_max_x - m_min_x, m_max_y - m_min_y);
    if (span < 1.0f) span = 100.0f;
    m_target = QVector3D(cx, cy, 0.5f * m_max_z_stack * m_z_scale);
    m_distance = span * 1.15f;
    update();
}

void SilisNative3DViewer::markInteracting() {
    m_interacting = true;
    m_settle_timer->start();
}

void SilisNative3DViewer::onInteractionSettled() {
    if (m_drag_btn == Qt::NoButton && m_keys.empty()) {
        m_interacting = false;
        update();
    }
}

void SilisNative3DViewer::buildCubeGeometry() {
    // 24 vertices: pos(3), normal(3), uv(2) - strictly CCW outward facing
    static const float verts[] = {
        // +Z (top)
        0,0,1,  0,0,1,  0,0,
        1,0,1,  0,0,1,  1,0,
        1,1,1,  0,0,1,  1,1,
        0,1,1,  0,0,1,  0,1,
        // -Z (bottom)
        0,0,0,  0,0,-1, 0,0,
        0,1,0,  0,0,-1, 0,1,
        1,1,0,  0,0,-1, 1,1,
        1,0,0,  0,0,-1, 1,0,
        // +Y (north)
        0,1,0,  0,1,0,  0,0,
        0,1,1,  0,1,0,  0,1,
        1,1,1,  0,1,0,  1,1,
        1,1,0,  0,1,0,  1,0,
        // -Y (south)
        0,0,0,  0,-1,0, 0,0,
        1,0,0,  0,-1,0, 1,0,
        1,0,1,  0,-1,0, 1,1,
        0,0,1,  0,-1,0, 0,1,
        // +X (east)
        1,0,0,  1,0,0,  0,0,
        1,1,0,  1,0,0,  1,0,
        1,1,1,  1,0,0,  1,1,
        1,0,1,  1,0,0,  0,1,
        // -X (west)
        0,0,0, -1,0,0,  0,0,
        0,0,1, -1,0,0,  0,1,
        0,1,1, -1,0,0,  1,1,
        0,1,0, -1,0,0,  1,0,
    };
    static const unsigned int indices[] = {
        0,1,2, 0,2,3,
        4,5,6, 4,6,7,
        8,9,10, 8,10,11,
        12,13,14, 12,14,15,
        16,17,18, 16,18,19,
        20,21,22, 20,22,23
    };

    m_vao.create();
    m_vao.bind();

    m_cube_vbo.create();
    m_cube_vbo.bind();
    m_cube_vbo.allocate(verts, sizeof(verts));

    m_cube_ebo.create();
    m_cube_ebo.bind();
    m_cube_ebo.allocate(indices, sizeof(indices));

    const int stride = 8 * sizeof(float);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 3, GL_FLOAT, GL_FALSE, stride, reinterpret_cast<void*>(0));
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 3, GL_FLOAT, GL_FALSE, stride, reinterpret_cast<void*>(3 * sizeof(float)));
    glEnableVertexAttribArray(2);
    glVertexAttribPointer(2, 2, GL_FLOAT, GL_FALSE, stride, reinterpret_cast<void*>(6 * sizeof(float)));

    m_vao.release();
}

void SilisNative3DViewer::initializeGL() {
    initializeOpenGLFunctions();
    glEnable(GL_DEPTH_TEST);
    glEnable(GL_CULL_FACE);
    glCullFace(GL_BACK);
    glFrontFace(GL_CCW);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);

    const char* renderer_cstr = reinterpret_cast<const char*>(glGetString(GL_RENDERER));
    if (renderer_cstr) {
        std::string r(renderer_cstr);
        m_software_gl = (r.find("llvmpipe") != std::string::npos ||
                         r.find("softpipe") != std::string::npos ||
                         r.find("SwiftShader") != std::string::npos ||
                         r.find("SWR") != std::string::npos);
    }

    m_program = new QOpenGLShaderProgram(this);
    m_program->addShaderFromSourceCode(QOpenGLShader::Vertex, VERT_SHADER);
    m_program->addShaderFromSourceCode(QOpenGLShader::Fragment, FRAG_SHADER);
    m_program->link();

    buildCubeGeometry();
    m_gl_ready = true;
}

void SilisNative3DViewer::resizeGL(int w, int h) {
    glViewport(0, 0, w, std::max(1, h));
}

void SilisNative3DViewer::uploadDirtyBatches() {
    for (auto& b : m_batches) {
        if (!b.dirty) continue;
        for (auto& t : b.tiles) {
            if (t.instance_count == 0) continue;
            if (!t.instance_vbo) {
                glGenBuffers(1, &t.instance_vbo);
            }
            glBindBuffer(GL_ARRAY_BUFFER, t.instance_vbo);
            glBufferData(GL_ARRAY_BUFFER, t.instances.size() * sizeof(float), t.instances.data(), GL_STATIC_DRAW);
            // Free CPU instance float mirror after VBO upload? Keep spans for LOD binary search; clear instances CPU vector cleanly to cut RAM!
            std::vector<float>().swap(t.instances);
        }
        glBindBuffer(GL_ARRAY_BUFFER, 0);
        b.dirty = false;
    }
}

void SilisNative3DViewer::extractFrustumPlanes(const QMatrix4x4& mvp, QVector4D planes[6]) const {
    const QVector4D r0 = mvp.row(0);
    const QVector4D r1 = mvp.row(1);
    const QVector4D r2 = mvp.row(2);
    const QVector4D r3 = mvp.row(3);
    planes[0] = r3 + r0; // left
    planes[1] = r3 - r0; // right
    planes[2] = r3 + r1; // bottom
    planes[3] = r3 - r1; // top
    planes[4] = r3 + r2; // near
    planes[5] = r3 - r2; // far
}

bool SilisNative3DViewer::isTileInFrustum(const QVector4D planes[6], const Tile3DChunk& t, float z0, float z1) const {
    for (int i = 0; i < 6; ++i) {
        const QVector4D& p = planes[i];
        float px = (p.x() >= 0.0f) ? t.max_x : t.min_x;
        float py = (p.y() >= 0.0f) ? t.max_y : t.min_y;
        float pz = (p.z() >= 0.0f) ? z1 : z0;
        if (p.x() * px + p.y() * py + p.z() * pz + p.w() < -1e-4f) {
            return false;
        }
    }
    return true;
}

void SilisNative3DViewer::paintGL() {
    glClearColor(0.09f, 0.10f, 0.12f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
    if (!m_program || !m_gl_ready) return;

    uploadDirtyBatches();

    if (m_translucent) {
        glEnable(GL_BLEND);
    } else {
        glDisable(GL_BLEND);
    }

    int view_h = std::max(1, height());
    float aspect = static_cast<float>(width()) / view_h;
    QMatrix4x4 proj;
    float near_p = std::clamp(m_distance * 0.004f, 0.02f, 4.0f);
    float far_p = std::max(4000.0f, m_distance * 15.0f);
    proj.perspective(45.0f, aspect, near_p, far_p);

    float rad_yaw = m_yaw * 3.14159265f / 180.0f;
    float rad_pitch = m_pitch * 3.14159265f / 180.0f;
    QVector3D eye(
        m_target.x() + m_distance * std::cos(rad_pitch) * std::sin(rad_yaw),
        m_target.y() - m_distance * std::cos(rad_pitch) * std::cos(rad_yaw),
        m_target.z() + m_distance * std::sin(rad_pitch)
    );
    QMatrix4x4 view;
    view.lookAt(eye, m_target, QVector3D(0.0f, 0.0f, 1.0f));
    QMatrix4x4 mvp = proj * view;

    QVector4D frustum[6];
    extractFrustumPlanes(mvp, frustum);

    // Approximate world-units-per-pixel at viewport center (~2 * tan(22.5 deg) / view_h = 0.8284 / view_h)
    const float world_per_px_base = 0.828427f / static_cast<float>(view_h);
    const float px_threshold = m_software_gl
        ? (m_interacting ? 1.15f : 0.95f)
        : (m_interacting ? 0.85f : 0.70f);
    const size_t frame_budget = m_software_gl
        ? (m_interacting ? 240000 : 550000)
        : (m_interacting ? 1500000 : 3500000);

    // Draw top-down (highest z_max -> lowest z_max) when opaque so Early-Z discards buried layers.
    // When translucent, draw bottom-up for proper alpha compositing.
    std::vector<size_t> order(m_batches.size());
    std::iota(order.begin(), order.end(), 0);
    std::sort(order.begin(), order.end(), [&](size_t a, size_t b) {
        if (m_translucent) {
            return m_batches[a].z_min < m_batches[b].z_min;
        }
        return m_batches[a].z_max > m_batches[b].z_max;
    });

    auto isViaOrContact = [](const std::string& n) {
        return n.rfind("via", 0) == 0 || n == "licon" || n == "mcon";
    };

    struct TileDrawPlan {
        size_t tile_idx;
        float dist;
        size_t count;
    };
    struct LayerDrawPlan {
        size_t batch_idx;
        bool is_substrate = false;
        double weight = 1.0;
        size_t wanted_total = 0;
        size_t budget = 0;
        std::vector<TileDrawPlan> tiles;
    };

    std::vector<LayerDrawPlan> plans;
    plans.reserve(order.size());
    std::vector<size_t> budgeted_plan_indices;
    size_t total_wanted = 0;

    for (size_t bi : order) {
        const auto& b = m_batches[bi];
        if (!b.visible || b.total_instances == 0) continue;
        float z0 = b.z_min * m_z_scale;
        float z1 = b.z_max * m_z_scale;
        if (z0 > m_clip_z * m_z_scale) continue;

        LayerDrawPlan plan;
        plan.batch_idx = bi;
        plan.is_substrate = (b.name == "substrate");
        bool is_via = isViaOrContact(b.name);
        plan.weight = is_via ? 0.25 : 1.0;
        plan.tiles.reserve(b.tiles.size());

        float layer_px_thresh = (m_software_gl && is_via) ? (px_threshold * 1.45f) : px_threshold;

        for (size_t ti = 0; ti < b.tiles.size(); ++ti) {
            const auto& t = b.tiles[ti];
            if (!t.instance_vbo || t.instance_count == 0) continue;
            if (!plan.is_substrate && !isTileInFrustum(frustum, t, z0, z1)) continue;

            float nearest_x = std::clamp(eye.x(), t.min_x, t.max_x);
            float nearest_y = std::clamp(eye.y(), t.min_y, t.max_y);
            float nearest_z = std::clamp(eye.z(), z0, z1);
            float dx = eye.x() - nearest_x;
            float dy = eye.y() - nearest_y;
            float dz = eye.z() - nearest_z;
            float tile_dist = std::max(1.0f, std::sqrt(dx * dx + dy * dy + dz * dz));

            size_t draw_count = t.instance_count;
            if (!plan.is_substrate && t.spans.size() == t.instance_count) {
                float min_world_span = tile_dist * world_per_px_base * layer_px_thresh;
                float lo_thresh = 1.30f * min_world_span;
                float hi_thresh = 0.60f * min_world_span;

                auto it_lo = std::lower_bound(
                    t.spans.begin(), t.spans.end(), lo_thresh,
                    [](float s, float thresh) { return s >= thresh; }
                );
                auto it_hi = std::lower_bound(
                    it_lo, t.spans.end(), hi_thresh,
                    [](float s, float thresh) { return s >= thresh; }
                );
                size_t lo_count = static_cast<size_t>(it_lo - t.spans.begin());
                size_t hi_count = static_cast<size_t>(it_hi - t.spans.begin());
                draw_count = lo_count;
                if (hi_count > lo_count) {
                    float mid_s = t.spans[(lo_count + hi_count) / 2];
                    float denom = std::max(1e-6f, lo_thresh - hi_thresh);
                    float alpha = std::clamp((mid_s - hi_thresh) / denom, 0.0f, 1.0f);
                    draw_count = lo_count + static_cast<size_t>(static_cast<float>(hi_count - lo_count) * alpha);
                }
                if (draw_count == 0) continue;
            }

            plan.tiles.push_back({ti, tile_dist, draw_count});
            plan.wanted_total += draw_count;
        }

        if (plan.tiles.empty()) continue;

        size_t pidx = plans.size();
        if (plan.is_substrate) {
            plan.budget = plan.wanted_total;
        } else {
            budgeted_plan_indices.push_back(pidx);
            total_wanted += plan.wanted_total;
        }
        plans.push_back(std::move(plan));
    }

    // Weighted fair water-filling prevents top metal / via layers from starving lower layers
    if (total_wanted <= frame_budget) {
        for (size_t pidx : budgeted_plan_indices) {
            plans[pidx].budget = plans[pidx].wanted_total;
        }
    } else {
        std::sort(budgeted_plan_indices.begin(), budgeted_plan_indices.end(), [&](size_t a, size_t b) {
            return (static_cast<double>(plans[a].wanted_total) / plans[a].weight) <
                   (static_cast<double>(plans[b].wanted_total) / plans[b].weight);
        });
        double rem_budget = static_cast<double>(frame_budget);
        double rem_weight = 0.0;
        for (size_t pidx : budgeted_plan_indices) rem_weight += plans[pidx].weight;
        for (size_t pidx : budgeted_plan_indices) {
            double share_unit = rem_budget / std::max(1e-6, rem_weight);
            size_t fair_cap = static_cast<size_t>(share_unit * plans[pidx].weight);
            size_t alloc = std::min(plans[pidx].wanted_total, fair_cap);
            plans[pidx].budget = alloc;
            rem_budget -= static_cast<double>(alloc);
            rem_weight -= plans[pidx].weight;
        }
    }

    float detail_fade = std::clamp(1.0f - (m_distance - 180.0f) / 360.0f, 0.0f, 1.0f);

    m_program->bind();
    m_program->setUniformValue("uMVP", mvp);
    m_program->setUniformValue("uZScale", m_z_scale);
    m_program->setUniformValue("uWorldPerPx", world_per_px_base);
    m_program->setUniformValue("uClipZ", m_clip_z * m_z_scale);
    m_program->setUniformValue("uEyePos", eye);
    m_program->setUniformValue("uDetailFade", detail_fade);

    m_vao.bind();
    for (const auto& plan : plans) {
        if (!plan.is_substrate && plan.budget == 0) continue;
        const auto& b = m_batches[plan.batch_idx];
        QVector4D col = b.color;
        if (!m_translucent) col.setW(1.0f);

        m_program->setUniformValue("uZMin", b.z_min);
        m_program->setUniformValue("uZMax", b.z_max);
        m_program->setUniformValue("uColor", col);

        // Scale proportionally across ALL visible tiles in the layer instead of dropping trailing tiles
        double layer_scale = (!plan.is_substrate && plan.wanted_total > plan.budget)
            ? static_cast<double>(plan.budget) / static_cast<double>(plan.wanted_total)
            : 1.0;

        for (const auto& tp : plan.tiles) {
            size_t draw_count = tp.count;
            if (layer_scale < 1.0) {
                draw_count = static_cast<size_t>(static_cast<double>(tp.count) * layer_scale);
                if (draw_count == 0 && tp.count > 0) draw_count = 1;
            }
            if (draw_count == 0) continue;

            const auto& t = b.tiles[tp.tile_idx];
            glBindBuffer(GL_ARRAY_BUFFER, t.instance_vbo);
            glEnableVertexAttribArray(3);
            glVertexAttribPointer(3, 4, GL_FLOAT, GL_FALSE, 4 * sizeof(float), nullptr);
            glVertexAttribDivisor(3, 1);

            glDrawElementsInstanced(
                GL_TRIANGLES, 36, GL_UNSIGNED_INT, nullptr,
                static_cast<GLsizei>(draw_count)
            );
        }
    }
    m_vao.release();
    m_program->release();
}

void SilisNative3DViewer::mousePressEvent(QMouseEvent* event) {
    setFocus(Qt::MouseFocusReason);
    m_last_mouse = event->pos();
    m_drag_btn = event->button();
}

void SilisNative3DViewer::mouseMoveEvent(QMouseEvent* event) {
    QPoint delta = event->pos() - m_last_mouse;
    m_last_mouse = event->pos();

    if (m_mouse_look || m_drag_btn == Qt::LeftButton) {
        m_yaw += delta.x() * 0.25f;
        m_pitch = std::clamp(m_pitch - delta.y() * 0.25f, -89.0f, 89.0f);
        markInteracting();
        update();
    } else if (m_drag_btn == Qt::RightButton || m_drag_btn == Qt::MiddleButton) {
        float pan_speed = m_distance * 0.0008f;
        float rad_yaw = m_yaw * 3.14159265f / 180.0f;
        QVector3D right(std::cos(rad_yaw), std::sin(rad_yaw), 0.0f);
        QVector3D forward(-std::sin(rad_yaw), std::cos(rad_yaw), 0.0f);
        m_target += right * (delta.x() * pan_speed);
        m_target -= forward * (delta.y() * pan_speed);
        markInteracting();
        update();
    }
}

void SilisNative3DViewer::mouseReleaseEvent(QMouseEvent* event) {
    m_drag_btn = Qt::NoButton;
    m_settle_timer->start();
    QOpenGLWidget::mouseReleaseEvent(event);
}

void SilisNative3DViewer::wheelEvent(QWheelEvent* event) {
    int delta = event->angleDelta().y();
    if (delta == 0) return;

    float steps = static_cast<float>(delta) / 120.0f;
    float factor = std::pow(0.72f, steps);
    if (delta > 0 && m_distance < 5.0f) {
        float rad_yaw = m_yaw * 3.14159265f / 180.0f;
        float rad_pitch = m_pitch * 3.14159265f / 180.0f;
        QVector3D look_dir(
            -std::cos(rad_pitch) * std::sin(rad_yaw),
            std::cos(rad_pitch) * std::cos(rad_yaw),
            -std::sin(rad_pitch)
        );
        m_target += look_dir * (std::max(0.5f, m_distance) * 0.35f * steps);
    } else {
        m_distance = std::max(0.05f, m_distance * factor);
    }
    markInteracting();
    update();
}

bool SilisNative3DViewer::event(QEvent* event) {
    if (event->type() == QEvent::ShortcutOverride) {
        auto* ke = static_cast<QKeyEvent*>(event);
        switch (ke->key()) {
            case Qt::Key_W: case Qt::Key_A: case Qt::Key_S: case Qt::Key_D:
            case Qt::Key_Q: case Qt::Key_Z: case Qt::Key_R: case Qt::Key_M:
            case Qt::Key_Up: case Qt::Key_Down: case Qt::Key_Left: case Qt::Key_Right:
                ke->accept();
                return true;
            default:
                break;
        }
    }
    return QOpenGLWidget::event(event);
}

void SilisNative3DViewer::keyPressEvent(QKeyEvent* event) {
    int k = event->key();
    if (k == Qt::Key_R) {
        fitInView();
        event->accept();
        return;
    }
    if (k == Qt::Key_M) {
        m_mouse_look = !m_mouse_look;
        setMouseTracking(m_mouse_look);
        setCursor(m_mouse_look ? Qt::CrossCursor : Qt::ArrowCursor);
        m_last_mouse = mapFromGlobal(QCursor::pos());
        event->accept();
        return;
    }
    if (k == Qt::Key_W || k == Qt::Key_A || k == Qt::Key_S || k == Qt::Key_D ||
        k == Qt::Key_Q || k == Qt::Key_Z || k == Qt::Key_Shift ||
        k == Qt::Key_Up || k == Qt::Key_Down || k == Qt::Key_Left || k == Qt::Key_Right) {
        m_keys.insert(k);
        markInteracting();
        if (!m_fly_timer->isActive()) m_fly_timer->start();
        event->accept();
        return;
    }
    QOpenGLWidget::keyPressEvent(event);
}

void SilisNative3DViewer::keyReleaseEvent(QKeyEvent* event) {
    m_keys.erase(event->key());
    if (m_keys.empty() && m_fly_timer->isActive()) {
        m_fly_timer->stop();
        m_settle_timer->start();
    }
    QOpenGLWidget::keyReleaseEvent(event);
}

void SilisNative3DViewer::focusOutEvent(QFocusEvent* event) {
    m_keys.clear();
    m_drag_btn = Qt::NoButton;
    if (m_fly_timer->isActive()) m_fly_timer->stop();
    m_settle_timer->start();
    QOpenGLWidget::focusOutEvent(event);
}

void SilisNative3DViewer::tickCamera() {
    if (m_keys.empty()) return;
    float mult = m_keys.count(Qt::Key_Shift) ? 3.0f : 1.0f;
    float span = std::max(10.0f, std::max(m_max_x - m_min_x, m_max_y - m_min_y));
    float step = std::max(1.0f, span * 0.008f) * mult;
    float rad_yaw = m_yaw * 3.14159265f / 180.0f;
    QVector3D right(std::cos(rad_yaw), std::sin(rad_yaw), 0.0f);
    QVector3D forward(-std::sin(rad_yaw), std::cos(rad_yaw), 0.0f);

    bool moved = false;
    if (m_keys.count(Qt::Key_W) || m_keys.count(Qt::Key_Up))    { m_target += forward * step; moved = true; }
    if (m_keys.count(Qt::Key_S) || m_keys.count(Qt::Key_Down))  { m_target -= forward * step; moved = true; }
    if (m_keys.count(Qt::Key_A) || m_keys.count(Qt::Key_Left))  { m_target -= right * step;   moved = true; }
    if (m_keys.count(Qt::Key_D) || m_keys.count(Qt::Key_Right)) { m_target += right * step;   moved = true; }
    if (m_keys.count(Qt::Key_Q)) { m_target.setZ(m_target.z() + step); moved = true; }
    if (m_keys.count(Qt::Key_Z)) { m_target.setZ(m_target.z() - step); moved = true; }
    if (moved) {
        markInteracting();
        update();
    }
}
