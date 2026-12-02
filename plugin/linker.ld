OUTPUT_FORMAT("elf64-littleaarch64", "elf64-littleaarch64", "elf64-littleaarch64")
OUTPUT_ARCH(aarch64)

PHDRS {
    code   PT_LOAD FLAGS(5); /* R-X */
    rodata PT_LOAD FLAGS(4); /* R-- */
    data   PT_LOAD FLAGS(6); /* RW- */
    dyn    PT_DYNAMIC;
}

SECTIONS {
    . = 0x0;
    __module_start = .;

    .text : ALIGN(0x1000) {
        KEEP(*(.text.mod0_header))
        KEEP(*(.text.trampolines))
        *(.text .text.*)
        . = ALIGN(0x1000);
    } :code

    .rodata : ALIGN(0x1000) {
        __rodata_start = .;
        KEEP(*(.rodata.mod0))
        *(.rodata .rodata.*)
    } :rodata

    .hash : { *(.hash) } :rodata
    .gnu.hash : { *(.gnu.hash) } :rodata
    .dynsym : { *(.dynsym) } :rodata
    .dynstr : { *(.dynstr) } :rodata
    .rela.dyn : { *(.rela.dyn) } :rodata
    .rela.plt : { *(.rela.plt) } :rodata
    .eh_frame_hdr : {
        __eh_frame_hdr_start = .;
        *(.eh_frame_hdr)
        __eh_frame_hdr_end = .;
    } :rodata
    .eh_frame : {
        *(.eh_frame)
        . = ALIGN(0x1000);
    } :rodata

    .data.rel.ro : ALIGN(0x1000) {
        __data_start = .;
        *(.data.rel.ro .data.rel.ro.*)
    } :data

    .got : { *(.got .got.*) } :data
    .got.plt : { *(.got.plt) } :data

    .init_array : ALIGN(8) {
        __init_array_start = .;
        KEEP(*(.init_array .init_array.*))
        __init_array_end = .;
    } :data

    .dynamic : {
        __dynamic_start = .;
        *(.dynamic)
    } :data :dyn

    .data : {
        *(.data .data.*)
    } :data

    .bss : ALIGN(8) {
        __bss_start = .;
        . = ALIGN(8);
        __rtld_module_object = .;
        . += 0x100;
        *(.bss .bss.*)
        *(COMMON)
        . = ALIGN(0x1000);
        __bss_end = .;
    } :data

    /DISCARD/ : {
        *(.comment)
        *(.note.*)
        *(.interp)
    }
}
