#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <pybind11/numpy.h>
#include "SilisNative3DViewer.h"

namespace py = pybind11;

PYBIND11_MODULE(silis_gds3d_viewer, m) {
    m.doc() = "Native Qt6 OpenGL 3.3 Core Instanced 3D IC Layout Viewer";

    py::class_<SilisNative3DViewer, std::unique_ptr<SilisNative3DViewer, py::nodelete>>(m, "SilisNative3DViewer")
        .def(py::init<uintptr_t>(), py::arg("parent_ptr") = 0)
        .def("clear", &SilisNative3DViewer::clear)
        .def("set_bounds", &SilisNative3DViewer::setBounds)
        .def("set_layer_data", &SilisNative3DViewer::setLayerData)
        .def("set_layer_array", [](SilisNative3DViewer& self,
                                    const std::string& name,
                                    py::array_t<float, py::array::c_style | py::array::forcecast> rects,
                                    float z_min, float z_max,
                                    float r, float g, float b, float a) {
            auto buf = rects.request();
            if (buf.ndim != 2 || buf.shape[1] != 4) {
                throw std::runtime_error("rects must have shape (N, 4) float32 [x, y, w, h]");
            }
            const size_t n = static_cast<size_t>(buf.shape[0]);
            const float* ptr = static_cast<const float*>(buf.ptr);
            self.setLayerPacked(name, ptr, n, z_min, z_max, r, g, b, a);
        })
        .def("set_layer_visible", &SilisNative3DViewer::setLayerVisible)
        .def("set_z_scale", &SilisNative3DViewer::setZScale)
        .def("set_clip_z", &SilisNative3DViewer::setClipZ)
        .def("set_translucent", &SilisNative3DViewer::setTranslucent)
        .def("set_camera_preset", &SilisNative3DViewer::setCameraPreset)
        .def("fit_in_view", &SilisNative3DViewer::fitInView)
        .def("get_ptr", &SilisNative3DViewer::getPtr);
}
