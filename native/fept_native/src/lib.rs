//! fept_native — быстрые куски FePt MD (fast-anything protocol).
//!
//! xyz_frame: тот же текстовый формат, что scripts/traj_writer.py::xyz_frame
//! (extended-XYZ для OVITO/VMD/ASE), только без Python-цикла по атомам.

use std::ffi::{CStr, CString};
use std::os::raw::c_char;

/// Python '{:.6f}'.format(v): фиксированная 6-знаковая запись; nan -> "nan".
fn fmt6(v: f64) -> String {
    if v.is_nan() {
        return String::from("nan");
    }
    format!("{:.6}", v)
}

/// Один extended-XYZ кадр. Символы приходят строкой через '\n'.
/// Возвращает C-строку (освобождать fept_free) или NULL при ошибке.
#[no_mangle]
pub extern "C" fn fept_xyz_frame(
    symbols_nl: *const c_char,
    count: usize,
    n: usize,
    pos: *const f64,
    cell: *const f64,
    energy: f64,
    has_energy: i32,
) -> *mut c_char {
    if symbols_nl.is_null() || cell.is_null() || (n > 0 && pos.is_null()) {
        return std::ptr::null_mut();
    }
    let syms = unsafe { CStr::from_ptr(symbols_nl) }.to_string_lossy();
    let symbols: Vec<&str> = if n == 0 {
        Vec::new()
    } else {
        syms.split('\n').collect()
    };
    if symbols.len() < n {
        return std::ptr::null_mut();
    }
    let cell_slice = unsafe { std::slice::from_raw_parts(cell, 9) };
    let pos_slice = if n == 0 {
        &[][..]
    } else {
        unsafe { std::slice::from_raw_parts(pos, n * 3) }
    };

    let mut lat = String::new();
    for (i, v) in cell_slice.iter().enumerate() {
        if i > 0 {
            lat.push(' ');
        }
        lat.push_str(&fmt6(*v));
    }

    let mut out = String::with_capacity(64 + n * 48);
    out.push_str(&count.to_string());
    out.push('\n');
    out.push_str("Lattice=\"");
    out.push_str(&lat);
    out.push_str("\" Properties=species:S:1:pos:R:3 pbc=\"T T T\"");
    if has_energy != 0 {
        out.push_str(" energy=");
        out.push_str(&fmt6(energy));
    }
    for i in 0..n {
        out.push('\n');
        out.push_str(symbols[i]);
        out.push(' ');
        out.push_str(&fmt6(pos_slice[3 * i]));
        out.push(' ');
        out.push_str(&fmt6(pos_slice[3 * i + 1]));
        out.push(' ');
        out.push_str(&fmt6(pos_slice[3 * i + 2]));
    }
    out.push('\n');

    match CString::new(out) {
        Ok(c) => c.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn fept_free(ptr: *mut c_char) {
    if !ptr.is_null() {
        unsafe {
            drop(CString::from_raw(ptr));
        }
    }
}

#[no_mangle]
pub extern "C" fn fept_bonds(
    n: usize,
    pos: *const f64,
    cell: *const f64,
    r_max: f64,
    out_i: *mut i32,
    out_j: *mut i32,
    out_s: *mut i32,
    out_d: *mut f64,
    cap: usize,
) -> i64 {
    if cell.is_null() || (n > 0 && pos.is_null()) {
        return -1;
    }
    let cellv = unsafe { std::slice::from_raw_parts(cell, 9) };
    let posv: &[f64] = if n == 0 {
        &[]
    } else {
        unsafe { std::slice::from_raw_parts(pos, n * 3) }
    };

    // Безопасный предел образов: если все scaled-координаты в [0,1),
    // достаточно +-1 по каждой оси.
    let k = 1i32;

    let mut m: i64 = 0;
    let write = !(out_i.is_null() || out_j.is_null() || out_s.is_null() || out_d.is_null());
    let cap_i = cap as i64;

    for i in 0..n {
        for j in 0..n {
            let dx0 = posv[j * 3] - posv[i * 3];
            let dy0 = posv[j * 3 + 1] - posv[i * 3 + 1];
            let dz0 = posv[j * 3 + 2] - posv[i * 3 + 2];
            for sx in -k..=k {
                for sy in -k..=k {
                    for sz in -k..=k {
                        if i == j && sx == 0 && sy == 0 && sz == 0 {
                            continue;
                        }
                        let sxf = sx as f64;
                        let syf = sy as f64;
                        let szf = sz as f64;
                        let dv0 = dx0 + (sxf * cellv[0] + syf * cellv[3] + szf * cellv[6]);
                        let dv1 = dy0 + (sxf * cellv[1] + syf * cellv[4] + szf * cellv[7]);
                        let dv2 = dz0 + (sxf * cellv[2] + syf * cellv[5] + szf * cellv[8]);
                        let d = (dv0 * dv0 + dv1 * dv1 + dv2 * dv2).sqrt();
                        if d < r_max {
                            if write && m < cap_i {
                                unsafe {
                                    *out_i.offset(m as isize) = i as i32;
                                    *out_j.offset(m as isize) = j as i32;
                                    *out_s.offset(m as isize * 3) = sx;
                                    *out_s.offset(m as isize * 3 + 1) = sy;
                                    *out_s.offset(m as isize * 3 + 2) = sz;
                                    *out_d.offset(m as isize) = d;
                                }
                            }
                            m += 1;
                        }
                    }
                }
            }
        }
    }
    m
}
