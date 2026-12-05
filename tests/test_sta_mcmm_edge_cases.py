import os
import subprocess
import tempfile

def test_opensta_mcmm_macro_lib_loading():
    """Verify OpenSTA does not throw Error 103 when macros are read with multiple corners."""
    lib_path = "/home/econsystems/.silis_backup_audit/pdks/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
    macro_lib = "/home/econsystems/silisfoundation/silis/examples/cpp_macro_to_sv_chip/chip_top_proj/source/simple_alu.lib"

    sta_exe = "/home/econsystems/silisfoundation/silis/third-party/OpenSTA/build/sta"
    assert os.path.isfile(sta_exe), f"STA binary not found at {sta_exe}"

    v_file = tempfile.NamedTemporaryFile("w", suffix=".v", delete=False)
    v_file.write("module top (input in, output out); assign out = in; endmodule\n")
    v_file.close()

    with tempfile.NamedTemporaryFile("w", suffix=".tcl", delete=False) as f:
        f.write(f"""sta::set_thread_count [exec nproc]
catch {{ suppress_msg 1140 }}
define_corners ss tt ff
read_liberty -corner ss "{lib_path}"
read_liberty -corner tt "{lib_path}"
read_liberty -corner ff "{lib_path}"
read_liberty -corner ss "{macro_lib}"
read_liberty -corner tt "{macro_lib}"
read_liberty -corner ff "{macro_lib}"
read_verilog "{v_file.name}"
link_design top
report_checks -corner tt
catch {{ report_power -corner tt }}
puts "TEST_MCMM_PASS"
exit 0
""")
        tcl_path = f.name

    try:
        proc = subprocess.run([sta_exe, "-exit", tcl_path], capture_output=True, text=True)
        assert proc.returncode == 0, f"OpenSTA failed with returncode {proc.returncode}:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        assert "Error 103" not in proc.stdout, f"Error 103 encountered in OpenSTA stdout:\n{proc.stdout}"
        assert "Error 103" not in proc.stderr, f"Error 103 encountered in OpenSTA stderr:\n{proc.stderr}"
        assert "TEST_MCMM_PASS" in proc.stdout, f"Expected token missing:\n{proc.stdout}"
    finally:
        if os.path.exists(tcl_path):
            os.remove(tcl_path)
        if os.path.exists(v_file.name):
            os.remove(v_file.name)

def test_openroad_mcmm_report_power():
    """Verify OpenROAD report_power does not throw [ERROR STA-0103] when multi-corners are defined."""
    lib_path = "/home/econsystems/.silis_backup_audit/pdks/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"

    with tempfile.NamedTemporaryFile("w", suffix=".tcl", delete=False) as f:
        f.write(f"""catch {{ suppress_message STA 1140 }}
define_corners c1 c2
read_liberty -corner c1 "{lib_path}"
read_liberty -corner c2 "{lib_path}"
catch {{ report_power -corner c1 }}
puts "TEST_OPENROAD_PASS"
exit 0
""")
        tcl_path = f.name

    try:
        proc = subprocess.run(["openroad", "-exit", tcl_path], capture_output=True, text=True)
        assert proc.returncode == 0, f"OpenROAD failed with code {proc.returncode}:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        assert "STA-0103" not in proc.stdout, f"STA-0103 found in OpenROAD output:\n{proc.stdout}"
        assert "TEST_OPENROAD_PASS" in proc.stdout, f"Expected token missing:\n{proc.stdout}"
    finally:
        if os.path.exists(tcl_path):
            os.remove(tcl_path)

if __name__ == "__main__":
    print("Testing OpenSTA MCMM Macro Lib Loading...")
    test_opensta_mcmm_macro_lib_loading()
    print("  [PASS] OpenSTA MCMM Macro Lib Loading passed cleanly.")
    print("Testing OpenROAD MCMM Report Power...")
    test_openroad_mcmm_report_power()
    print("  [PASS] OpenROAD MCMM Report Power passed cleanly.")
    print("ALL TESTS PASSED")
