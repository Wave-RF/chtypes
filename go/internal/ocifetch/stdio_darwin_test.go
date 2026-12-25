package ocifetch

import "syscall"

// redirectDescriptor makes descriptor to a copy of from.
func redirectDescriptor(from, to int) error { return syscall.Dup2(from, to) }
