# ==============================================================================
# silis_fp.tcl - Silis ASIC High-Level Floorplanning Commands for OpenROAD
# Hides low-level ODB database plumbing from users.
# ==============================================================================

proc _silis_snap {val} {
    set snapped [expr {round($val / 0.005) * 0.005}]
    return [format "%.3f" $snapped]
}

# ------------------------------------------------------------------------------
# create_fence: Creates an exclusive physical fence for a hierarchical module
# Syntax: create_fence -module <name> -box {x1 y1 x2 y2} [-density <0.0-1.0>] [-halo {l r b t}]
# ------------------------------------------------------------------------------
proc create_fence {args} {
    set mod ""
    set box {}
    set boxes {}
    set density 0.60
    set halo {}

    set i 0
    while {$i < [llength $args]} {
        set opt [lindex $args $i]
        if {$opt eq "-module"} {
            incr i; set mod [lindex $args $i]
        } elseif {$opt eq "-box"} {
            incr i; set box [lindex $args $i]
        } elseif {$opt eq "-boxes"} {
            incr i; set boxes [lindex $args $i]
        } elseif {$opt eq "-density"} {
            incr i; set density [lindex $args $i]
        } elseif {$opt eq "-halo"} {
            incr i; set halo [lindex $args $i]
        }
        incr i
    }

    if {$boxes ne ""} {
        create_region -module $mod -boxes $boxes -type exclusive -density $density -halo $halo
        return
    }

    if {$mod eq "" || [llength $box] != 4} {
        puts "\[ERR\] create_fence usage: create_fence -module <name> -box {x1 y1 x2 y2} \[-density <0.0-1.0>\] \[-halo {l r b t}\]"
        return
    }

    create_region -module $mod -box $box -type exclusive -density $density -halo $halo
}

# ------------------------------------------------------------------------------
# create_region: Creates an inclusive or exclusive region for a hierarchical module
# Syntax: create_region -module <name> -box {x1 y1 x2 y2} [-type inclusive|exclusive] [-density <0.0-1.0>] [-halo {l r b t}]
# ------------------------------------------------------------------------------
proc create_region {args} {
    set mod ""
    set reg_override ""
    set box {}
    set boxes {}
    set rtype "inclusive"
    set density 0.60
    set halo {}

    set i 0
    while {$i < [llength $args]} {
        set opt [lindex $args $i]
        if {$opt eq "-module"} {
            incr i; set mod [lindex $args $i]
        } elseif {$opt eq "-name"} {
            incr i; set reg_override [lindex $args $i]
        } elseif {$opt eq "-box"} {
            incr i; set box [lindex $args $i]
        } elseif {$opt eq "-boxes"} {
            incr i; set boxes [lindex $args $i]
        } elseif {$opt eq "-type"} {
            incr i; set rtype [string tolower [lindex $args $i]]
        } elseif {$opt eq "-density"} {
            incr i; set density [lindex $args $i]
        } elseif {$opt eq "-halo"} {
            incr i; set halo [lindex $args $i]
        }
        incr i
    }

    if {$boxes ne ""} {
        foreach b $boxes {
            if {$reg_override ne ""} {
                create_region -name $reg_override -module $mod -box $b -type $rtype -density $density -halo $halo
            } else {
                create_region -module $mod -box $b -type $rtype -density $density -halo $halo
            }
        }
        return
    }

    if {$mod eq "" || [llength $box] != 4} {
        puts "\[ERR\] create_region usage: create_region -module <name> \[-name <region>\] -box {x1 y1 x2 y2} \[-type inclusive|exclusive\] \[-density <float>\] \[-halo {l r b t}\]"
        return
    }

    set block [::ord::get_db_block]
    if {$block eq "NULL" || $block eq ""} {
        puts "\[WARN\] No active block in OpenROAD to create region for $mod."
        return
    }
    set tech [::ord::get_db_tech]
    if {$tech eq "NULL" || $tech eq ""} {
        set dbu 1000
    } else {
        set dbu [$tech getDbUnitsPerMicron]
    }

    set clean_mod [string map {"/" "_"} $mod]
    # Preserve explicit -name override (e.g. PD_LOWPWR_ALU) while matching instances by -module (e.g. u_lowp_alu)
    if {$reg_override ne ""} {
        set reg_name [string map {"/" "_"} $reg_override]
    } else {
        set reg_name $clean_mod
    }
    set grp_name "group_${reg_name}"

    set odb_rtype [expr {$rtype eq "exclusive" ? "EXCLUSIVE" : "INCLUSIVE"}]

    set r [$block findRegion $reg_name]
    set is_new 0
    if {$r eq "NULL" || $r eq ""} {
        set r [odb::dbRegion_create $block $reg_name]
        $r setRegionType $odb_rtype
        set is_new 1
    }

    set x1 [_silis_snap [lindex $box 0]]
    set y1 [_silis_snap [lindex $box 1]]
    set x2 [_silis_snap [lindex $box 2]]
    set y2 [_silis_snap [lindex $box 3]]

    # Clamp region strictly inset from core bounds (>= 4 site widths / 2 row heights)
    # so OpenROAD dpl::Opendp::brickPlace2 never indexes flush on row_site_count (Signal 11).
    set core_rect [$block getCoreArea]
    set core_llx [expr {[$core_rect xMin] / $dbu}]
    set core_lly [expr {[$core_rect yMin] / $dbu}]
    set core_urx [expr {[$core_rect xMax] / $dbu}]
    set core_ury [expr {[$core_rect yMax] / $dbu}]
    set inset_x 1.84
    set inset_y 5.44
    set safe_x1 [_silis_snap [expr {$core_llx + $inset_x}]]
    set safe_y1 [_silis_snap [expr {$core_lly + $inset_y}]]
    set safe_x2 [_silis_snap [expr {$core_urx - $inset_x}]]
    set safe_y2 [_silis_snap [expr {$core_ury - $inset_y}]]
    if {$x1 < $safe_x1} { set x1 $safe_x1 }
    if {$y1 < $safe_y1} { set y1 $safe_y1 }
    if {$x2 > $safe_x2} { set x2 $safe_x2 }
    if {$y2 > $safe_y2} { set y2 $safe_y2 }

    set x1_dbu [expr {int($x1 * $dbu)}]
    set y1_dbu [expr {int($y1 * $dbu)}]
    set x2_dbu [expr {int($x2 * $dbu)}]
    set y2_dbu [expr {int($y2 * $dbu)}]

    if {$is_new || [llength [$r getBoundaries]] == 0} {
        catch { odb::dbBox_create $r $x1_dbu $y1_dbu $x2_dbu $y2_dbu }
    }

    set existing_groups [$r getGroups]
    if {[llength $existing_groups] > 0} {
        set g [lindex $existing_groups 0]
        set grp_name [$g getName]
    } else {
        set g [$block findGroup $grp_name]
        if {$g eq "NULL" || $g eq ""} {
            set g [odb::dbGroup_create $block $grp_name]
            # Only attach group to region if region is EXCLUSIVE (fence).
            # For INCLUSIVE regions, attaching group directly causes GPL to enforce strict local fence density
            # leading to GPL-0301 utilization overflow when fixed tapcells and std cells occupy the box.
            if {$odb_rtype eq "EXCLUSIVE"} {
                $r addGroup $g
            }
        }
    }

    # Also check if this module belongs to any UPF Power Domain region (e.g. PD_COMPUTE, PD_LOWPWR)
    # and attach group to the parent power domain region so RePlAce has non-zero instance area!
    foreach pd_r [$block getRegions] {
        set pd_name [$pd_r getName]
        if {($pd_r ne $r) && ([string match "*PD_*" $pd_name] || [string match "*pd_*" $pd_name])} {
            set clean_pd [string map {"region_" "" "PD_" "" "pd_" ""} $pd_name]
            set clean_pd_lower [string tolower $clean_pd]
            set mod_lower [string tolower $mod]
            if {[string match "*${clean_pd_lower}*" $mod_lower] || [string match "*${mod_lower}*" $clean_pd_lower]} {
                catch { $pd_r addGroup $g }
                puts "\[SILIS\] Linked module group '$grp_name' to parent Power Domain region '$pd_name'."
            }
        }
    }

    if {$is_new || [llength [$g getInsts]] == 0} {
        set inst_count 0
        foreach inst [$block getInsts] {
            set iname [$inst getName]
            if {[string match "${mod}/*" $iname] || $iname eq $mod} {
                catch { $g addInst $inst }
                incr inst_count
            }
        }
        puts "\[SILIS\] Region '$reg_name' ($x1, $y1) to ($x2, $y2) group '$grp_name' bound ($inst_count instances)."
    } else {
        puts "\[SILIS\] Appended rectilinear box ($x1, $y1) to ($x2, $y2) to region '$reg_name' (group '$grp_name': [llength [$g getInsts]] instances)."
    }

    # 4-strip perimeter blockage for halo keepout around region (preserving interior)
    if {[llength $halo] == 4} {
        set hl [lindex $halo 0]; set hr [lindex $halo 1]
        set hb [lindex $halo 2]; set ht [lindex $halo 3]

        if {$hl > 0 || $hr > 0 || $hb > 0 || $ht > 0} {
            set bx1 [_silis_snap [expr {max($core_llx, $x1 - $hl)}]]
            set by1 [_silis_snap [expr {max($core_lly, $y1 - $hb)}]]
            set bx2 [_silis_snap [expr {min($core_urx, $x2 + $hr)}]]
            set by2 [_silis_snap [expr {min($core_ury, $y2 + $ht)}]]

            proc _silis_strip_clears_macros {blk dbu sx1 sy1 sx2 sy2} {
                foreach mi [$blk getInsts] {
                    set m [$mi getMaster]
                    if {[$m getType] eq "BLOCK" || [$m getType] eq "MACRO"} {
                        set mb [$mi getBBox]
                        set mx1 [expr {[$mb xMin] / $dbu}]
                        set my1 [expr {[$mb yMin] / $dbu}]
                        set mx2 [expr {[$mb xMax] / $dbu}]
                        set my2 [expr {[$mb yMax] / $dbu}]
                        if {$sx1 < $mx2 && $sx2 > $mx1 && $sy1 < $my2 && $sy2 > $my1} {
                            return 0
                        }
                    }
                }
                return 1
            }

            # Left strip
            if {$hl > 0 && $bx1 < $x1 && [_silis_strip_clears_macros $block $dbu $bx1 $by1 $x1 $by2]} {
                catch { ::create_blockage -soft -region [list $bx1 $by1 $x1 $by2] }
            }
            # Right strip
            if {$hr > 0 && $x2 < $bx2 && [_silis_strip_clears_macros $block $dbu $x2 $by1 $bx2 $by2]} {
                catch { ::create_blockage -soft -region [list $x2 $by1 $bx2 $by2] }
            }
            # Bottom strip
            if {$hb > 0 && $by1 < $y1 && [_silis_strip_clears_macros $block $dbu $x1 $by1 $x2 $y1]} {
                catch { ::create_blockage -soft -region [list $x1 $by1 $x2 $y1] }
            }
            # Top strip
            if {$ht > 0 && $y2 < $by2 && [_silis_strip_clears_macros $block $dbu $x1 $y2 $x2 $by2]} {
                catch { ::create_blockage -soft -region [list $x1 $y2 $x2 $by2] }
            }
            puts "\[SILIS\] Added 4-strip soft halo keepout around region '$reg_name' (L:$hl R:$hr B:$hb T:$ht)."
        }
    }
}

# ------------------------------------------------------------------------------
# place_macro: Places a hard macro with orientation, snapping, FIRM status & halo
# Syntax: place_macro -inst <name> [-cell <name>] -origin {x y} [-orient <R0..MY90>] [-halo {l r b t}]
# ------------------------------------------------------------------------------
proc place_macro {args} {
    set inst ""
    set cell ""
    set origin {}
    set orient "R0"
    set halo {}

    set i 0
    while {$i < [llength $args]} {
        set opt [lindex $args $i]
        if {$opt eq "-inst" || $opt eq "-name" || $opt eq "-macro_name"} {
            incr i; set inst [lindex $args $i]
        } elseif {$opt eq "-cell"} {
            incr i; set cell [lindex $args $i]
        } elseif {$opt eq "-origin" || $opt eq "-location"} {
            incr i; set origin [lindex $args $i]
        } elseif {$opt eq "-orient" || $opt eq "-orientation"} {
            incr i; set orient [lindex $args $i]
        } elseif {$opt eq "-halo"} {
            incr i; set halo [lindex $args $i]
        }
        incr i
    }

    if {$inst eq "" || [llength $origin] != 2} {
        puts "\[ERR\] place_macro usage: place_macro -inst <name> \[-cell <cell>\] -origin {x y} \[-orient R0..MY90\] \[-halo {l r b t}\]"
        return
    }

    set ox [_silis_snap [lindex $origin 0]]
    set oy [_silis_snap [lindex $origin 1]]

    # Canonical DEF to OpenROAD orientation mapping
    switch -- $orient {
        "N"     { set orient "R0" }
        "S"     { set orient "R180" }
        "W"     { set orient "R90" }
        "E"     { set orient "R270" }
        "FN"    { set orient "MY" }
        "FS"    { set orient "MX" }
        "FW"    { set orient "MXR90" }
        "FE"    { set orient "MYR90" }
        "MX90"  { set orient "MXR90" }
        "MY90"  { set orient "MYR90" }
    }

    # Resolve hierarchical instance name (e.g. u_sram -> u_sram_1k/u_sram) if leaf name passed
    set _blk [::ord::get_db_block]
    if {$_blk ne "NULL" && $_blk ne ""} {
        set _found [$_blk findInst $inst]
        if {$_found eq "NULL" || $_found eq ""} {
            set _cand ""
            foreach _io [$_blk getInsts] {
                set _in [$_io getName]
                set _mn [[$_io getMaster] getName]
                if {[string match "*/$inst" $_in] && ($cell eq "" || $_mn eq $cell)} {
                    set _cand $_in
                    break
                }
            }
            if {$_cand eq "" && $cell ne ""} {
                foreach _io [$_blk getInsts] {
                    set _mn [[$_io getMaster] getName]
                    if {$_mn eq $cell && [$_io getPlacementStatus] eq "NONE"} {
                        set _cand [$_io getName]
                        break
                    }
                }
            }
            if {$_cand ne ""} {
                puts "\[SILIS\] Resolved hierarchical macro '$inst' -> '$_cand'"
                set inst $_cand
            }
        }
    }

    # Execute firm placement in OpenROAD using -location so (ox, oy) is the exact lower-left of the box
    set place_err ""
    if {$cell ne ""} {
        if {[catch { place_inst -name $inst -cell $cell -location "$ox $oy" -status FIRM -orientation $orient } place_err]} {
            puts "\[SILIS ERR\] place_inst failed for '$inst': $place_err"
        }
    } else {
        if {[catch { place_inst -name $inst -location "$ox $oy" -status FIRM -orientation $orient } place_err]} {
            puts "\[SILIS ERR\] place_inst failed for '$inst': $place_err"
        }
    }
    puts "\[SILIS\] Placed macro '$inst' at ($ox, $oy) orientation $orient."

    # Halo blockage around macro
    if {[llength $halo] == 4} {
        set hl [lindex $halo 0]; set hr [lindex $halo 1]
        set hb [lindex $halo 2]; set ht [lindex $halo 3]
        if {$hl > 0 || $hr > 0 || $hb > 0 || $ht > 0} {
            set block [::ord::get_db_block]
            if {$block eq "NULL" || $block eq ""} {
                return
            }
            set inst_obj [$block findInst $inst]
            if {$inst_obj ne "NULL" && $inst_obj ne ""} {
                set bbox [$inst_obj getBBox]
                set dbu [[::ord::get_db_tech] getDbUnitsPerMicron]
                set x1 [expr {[$bbox xMin] * 1.0 / $dbu}]
                set y1 [expr {[$bbox yMin] * 1.0 / $dbu}]
                set x2 [expr {[$bbox xMax] * 1.0 / $dbu}]
                set y2 [expr {[$bbox yMax] * 1.0 / $dbu}]
                set bx1 [_silis_snap [expr {$x1 - $hl}]]
                set by1 [_silis_snap [expr {$y1 - $hb}]]
                set bx2 [_silis_snap [expr {$x2 + $hr}]]
                set by2 [_silis_snap [expr {$y2 + $ht}]]
                
                set die_bbox [$block getDieArea]
                set die_x1 [expr {[$die_bbox xMin] * 1.0 / $dbu}]
                set die_y1 [expr {[$die_bbox yMin] * 1.0 / $dbu}]
                set die_x2 [expr {[$die_bbox xMax] * 1.0 / $dbu}]
                set die_y2 [expr {[$die_bbox yMax] * 1.0 / $dbu}]
                if {$bx1 < $die_x1} { set bx1 $die_x1 }
                if {$by1 < $die_y1} { set by1 $die_y1 }
                if {$bx2 > $die_x2} { set bx2 $die_x2 }
                if {$by2 > $die_y2} { set by2 $die_y2 }

                if {$bx1 < $bx2 && $by1 < $by2} {
                    catch { ::create_blockage -region [list $bx1 $by1 $bx2 $by2] }
                    puts "\[SILIS\] Created halo blockage for macro '$inst' ($bx1, $by1) to ($bx2, $by2)."
                }
            }
        }
    }
}
