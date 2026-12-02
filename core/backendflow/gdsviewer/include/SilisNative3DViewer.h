#pragma once

#include <QOpenGLWidget>
#include <QOpenGLFunctions_3_3_Core>
#include <QOpenGLShaderProgram>
#include <QOpenGLBuffer>
#include <QOpenGLVertexArrayObject>
#include <QMatrix4x4>
#include <QVector3D>
#include <QVector4D>
#include <QPoint>
#include <QMouseEvent>
#include <QWheelEvent>
#include <QKeyEvent>
#include <QTimer>
#include <QEvent>
#include <QFocusEvent>

#include <string>
#include <vector>
#include <unordered_map>
#include <unordered_set>
#include <cstdint>

/**
 * Spatial tile inside a layer, sorted descending by max(w, h) for O(log N)
 * LOD prefix drawing and fast camera-frustum AABB culling.
 */
struct Tile3DChunk {
    float min_x = 0.0f, min_y = 0.0f;
    float max_x = 0.0f, max_y = 0.0f;
    std::vector<float> instances; // packed [x, y, w, h] * count
    std::vector<float> spans;     // max(w, h) descending, length == count
    GLuint instance_vbo = 0;
    size_t instance_count = 0;
};

struct Layer3DBatch {
    std::string name;
    float z_min = 0.0f;
    float z_max = 1.0f;
    QVector4D color = QVector4D(0.4f, 0.7f, 1.0f, 1.0f);
    bool visible = true;
    size_t total_instances = 0;
    std::vector<Tile3DChunk> tiles;
    bool dirty = false;
};

/**
 * Hardware-accelerated OpenGL 3.3 Core instanced 3D IC layout viewer
 * with 16x16 spatial tiling, clip-space frustum culling, descending-span LOD,
 * Early-Z opaque ordering, and optional X-ray alpha blending.
 */
class SilisNative3DViewer : public QOpenGLWidget, protected QOpenGLFunctions_3_3_Core {
    Q_OBJECT
public:
    explicit SilisNative3DViewer(uintptr_t parent_ptr = 0);
    ~SilisNative3DViewer() override;

    void clear();
    void setBounds(float min_x, float min_y, float max_x, float max_y);
    void setLayerData(
        const std::string& name,
        const std::vector<float>& x,
        const std::vector<float>& y,
        const std::vector<float>& w,
        const std::vector<float>& h,
        float z_min,
        float z_max,
        float r, float g, float b, float a
    );
    void setLayerPacked(
        const std::string& name,
        const float* xywh_data,
        size_t count,
        float z_min,
        float z_max,
        float r, float g, float b, float a
    );
    void setLayerVisible(const std::string& name, bool visible);
    void setZScale(float scale);
    void setClipZ(float max_z);
    void setTranslucent(bool enabled);
    void setCameraPreset(const std::string& preset);
    void fitInView();
    uintptr_t getPtr() const;

protected:
    void initializeGL() override;
    void resizeGL(int w, int h) override;
    void paintGL() override;

    bool event(QEvent* event) override;
    void mousePressEvent(QMouseEvent* event) override;
    void mouseMoveEvent(QMouseEvent* event) override;
    void mouseReleaseEvent(QMouseEvent* event) override;
    void wheelEvent(QWheelEvent* event) override;
    void keyPressEvent(QKeyEvent* event) override;
    void keyReleaseEvent(QKeyEvent* event) override;
    void focusOutEvent(QFocusEvent* event) override;

private:
    void tickCamera();
    void onInteractionSettled();
    void markInteracting();
    void releaseLayerVBOs(Layer3DBatch& b);
    void uploadDirtyBatches();
    void buildCubeGeometry();
    void extractFrustumPlanes(const QMatrix4x4& mvp, QVector4D planes[6]) const;
    bool isTileInFrustum(const QVector4D planes[6], const Tile3DChunk& t, float z0, float z1) const;

    QOpenGLShaderProgram* m_program = nullptr;
    QOpenGLVertexArrayObject m_vao;
    QOpenGLBuffer m_cube_vbo{QOpenGLBuffer::VertexBuffer};
    QOpenGLBuffer m_cube_ebo{QOpenGLBuffer::IndexBuffer};
    bool m_gl_ready = false;
    bool m_software_gl = false;

    std::vector<Layer3DBatch> m_batches;
    std::unordered_map<std::string, size_t> m_batch_map;

    float m_min_x = 0.0f, m_min_y = 0.0f, m_max_x = 100.0f, m_max_y = 100.0f;
    float m_max_z_stack = 15.0f;
    float m_z_scale = 1.0f;
    float m_clip_z = 1000.0f;
    bool m_translucent = false;
    bool m_interacting = false;

    // Orbit camera
    QVector3D m_target = QVector3D(50.0f, 50.0f, 0.0f);
    float m_distance = 160.0f;
    float m_yaw = 45.0f;
    float m_pitch = 35.0f;

    QPoint m_last_mouse;
    Qt::MouseButton m_drag_btn = Qt::NoButton;
    bool m_mouse_look = false;
    std::unordered_set<int> m_keys;
    QTimer* m_fly_timer = nullptr;
    QTimer* m_settle_timer = nullptr;
};
