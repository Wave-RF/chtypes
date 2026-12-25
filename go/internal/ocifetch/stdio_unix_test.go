//go:build linux || darwin

package ocifetch

import (
	"os"
	"syscall"
)

// dupDescriptor returns a copy of descriptor fd that no child process inherits.
func dupDescriptor(fd int) (*os.File, error) {
	syscall.ForkLock.RLock()
	defer syscall.ForkLock.RUnlock()
	saved, err := syscall.Dup(fd)
	if err != nil {
		return nil, os.NewSyscallError("dup", err)
	}
	syscall.CloseOnExec(saved)
	return os.NewFile(uintptr(saved), "saved descriptor"), nil
}
