BIN_DIR := ../bin
MAC_TARGET := $(BIN_DIR)/skydive-mac
HUD_TARGET := $(BIN_DIR)/skydive-hud

.PHONY: all clean

all: $(MAC_TARGET) $(HUD_TARGET)

$(MAC_TARGET): skydive_mac.swift
	@mkdir -p $(BIN_DIR)
	swiftc -O skydive_mac.swift \
		-framework AppKit \
		-framework ApplicationServices \
		-framework CoreGraphics \
		-o $(MAC_TARGET)

$(HUD_TARGET): skydive_hud.swift
	@mkdir -p $(BIN_DIR)
	swiftc -O skydive_hud.swift \
		-framework AppKit \
		-framework SwiftUI \
		-o $(HUD_TARGET)

clean:
	rm -f $(MAC_TARGET) $(HUD_TARGET)
