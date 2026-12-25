package ocifetch

import "syscall"

// redirectDescriptor makes descriptor to a copy of from. Dup2 does not exist on
// every Linux architecture; Dup3 does.
func redirectDescriptor(from, to int) error { return syscall.Dup3(from, to, 0) }
