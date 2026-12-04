// SPDX-License-Identifier: MIT
/* Export the UVM device lifecycle used by nvidia_uvm.ko. */
#include <linux/module.h>
#include "uvm_node.h"

EXPORT_SYMBOL_GPL(nv_rs_uvm_node_init);
EXPORT_SYMBOL_GPL(nv_rs_uvm_node_exit);
