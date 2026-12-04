// SPDX-License-Identifier: MIT
/*
 * The UVM module owns activation and lifetime of the CUDA-facing device.
 * The implementation lives with RM in nvidia.ko; passing THIS_MODULE into
 * its registration path makes every open device file pin this module.
 */
#include <linux/module.h>

extern int nv_rs_uvm_node_init(struct module *owner);
extern void nv_rs_uvm_node_exit(void);

static int __init nv_rs_uvm_init(void)
{
    return nv_rs_uvm_node_init(THIS_MODULE);
}

static void __exit nv_rs_uvm_exit(void)
{
    nv_rs_uvm_node_exit();
}

module_init(nv_rs_uvm_init);
module_exit(nv_rs_uvm_exit);
MODULE_LICENSE("Dual MIT/GPL");
MODULE_AUTHOR("nvidia-driver-rs");
MODULE_DESCRIPTION("UVM device lifecycle for the OS.Dog nvdriver backend");
MODULE_VERSION("0.2.0");
