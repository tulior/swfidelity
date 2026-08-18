.PHONY: all setup audit-swf swf-patch-template test-patcher render render-hdr render-enhanced render-risograph render-surround render-enhanced-surround render-risograph-surround validate validate-hdr validate-surround validate-enhanced validate-risograph

INPUT ?= badger.swf
OUTPUT ?= output/badger-4k-youtube.mp4
HDR_OUTPUT ?= output/badger-4k-youtube-hdr10.mp4
SURROUND_OUTPUT ?= output/badger-4k-youtube-hdr10-surround.mp4
ENHANCED_OUTPUT ?= output/badger-4k-youtube-hdr10-enhanced.mp4
ENHANCED_SURROUND_OUTPUT ?= output/badger-4k-youtube-hdr10-enhanced-surround.mp4
RISO_OUTPUT ?= output/badger-4k-youtube-hdr10-luminous-risograph.mp4
RISO_SURROUND_OUTPUT ?= output/badger-4k-youtube-hdr10-luminous-risograph-surround.mp4
SUPERSAMPLE ?= 2
RUFFLE_QUALITY ?= high
QUALITY_DOWNSCALER ?= ewa_lanczos
QUALITY_ANTIRINGING ?= 0.8
QUALITY_CAS ?= 0.05
RISO_BLOOM_SIGMA ?= 11
RISO_BLOOM_OPACITY ?= 0.10
SWF_AUDIT_OUTPUT ?= output/audit/badger-swf-audit.json
SWF_PATCH_TEMPLATE ?= conservation/badger-patch.json

all: render

setup:
	./scripts/bootstrap-ruffle.sh

audit-swf:
	./scripts/swf-conserve.py audit "$(INPUT)" --output "$(SWF_AUDIT_OUTPUT)" --force

swf-patch-template:
	./scripts/swf-conserve.py template "$(INPUT)" --output "$(SWF_PATCH_TEMPLATE)"

test-patcher:
	python3 -m unittest discover -s tests -v

render:
	./render.sh "$(INPUT)" "$(OUTPUT)"

render-hdr:
	./render-hdr.sh "$(INPUT)" "$(HDR_OUTPUT)"

render-enhanced:
	SUPERSAMPLE="$(SUPERSAMPLE)" RUFFLE_QUALITY="$(RUFFLE_QUALITY)" \
	QUALITY_DOWNSCALER="$(QUALITY_DOWNSCALER)" \
	QUALITY_ANTIRINGING="$(QUALITY_ANTIRINGING)" QUALITY_CAS="$(QUALITY_CAS)" \
	./render-hdr.sh "$(INPUT)" "$(ENHANCED_OUTPUT)"

render-risograph:
	VIDEO_STYLE=luminous-risograph SUPERSAMPLE="$(SUPERSAMPLE)" \
	RUFFLE_QUALITY="$(RUFFLE_QUALITY)" QUALITY_DOWNSCALER="$(QUALITY_DOWNSCALER)" \
	QUALITY_ANTIRINGING="$(QUALITY_ANTIRINGING)" QUALITY_CAS=0 \
	RISO_BLOOM_SIGMA="$(RISO_BLOOM_SIGMA)" RISO_BLOOM_OPACITY="$(RISO_BLOOM_OPACITY)" \
	./render-hdr.sh "$(INPUT)" "$(RISO_OUTPUT)"

render-surround:
	./render-surround.sh "$(INPUT)" "$(HDR_OUTPUT)" "$(SURROUND_OUTPUT)"

render-enhanced-surround:
	./render-surround.sh "$(INPUT)" "$(ENHANCED_OUTPUT)" "$(ENHANCED_SURROUND_OUTPUT)"

render-risograph-surround:
	./render-surround.sh "$(INPUT)" "$(RISO_OUTPUT)" "$(RISO_SURROUND_OUTPUT)"

validate:
	./scripts/validate-video.py "$(OUTPUT)" --source "$(INPUT)"

validate-hdr:
	./scripts/validate-hdr-video.py "$(HDR_OUTPUT)" --source "$(INPUT)"

validate-surround:
	./scripts/validate-hdr-video.py "$(SURROUND_OUTPUT)" --source "$(INPUT)" --audio-layouts stereo,5.1 --forbid-edit-lists
	./scripts/validate-surround-audio.py "$(SURROUND_OUTPUT)"

validate-enhanced:
	./scripts/validate-hdr-video.py "$(ENHANCED_SURROUND_OUTPUT)" --source "$(INPUT)" --audio-layouts stereo,5.1 --forbid-edit-lists
	./scripts/validate-surround-audio.py "$(ENHANCED_SURROUND_OUTPUT)"

validate-risograph:
	./scripts/validate-hdr-video.py "$(RISO_SURROUND_OUTPUT)" --source "$(INPUT)" --audio-layouts stereo,5.1 --forbid-edit-lists
	./scripts/validate-surround-audio.py "$(RISO_SURROUND_OUTPUT)"
