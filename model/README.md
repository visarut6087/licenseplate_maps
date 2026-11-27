# model/

โมเดลสำเร็จสำหรับ `licenseplate_maps` ทุก path ของบริการอ้างอิงจากโฟลเดอร์โปรเจกต์

บริการปัจจุบันใช้ `backend/pipeline.py` ตามลำดับ Detector → `classify.pt` บนแพตช์รอบป้าย → ภาพตัดจากกรอบ Detector → OCR → ตรวจรูปแบบทะเบียนตาม class ที่โมเดลเลือก ค่า `CLASSIFY_CONF` เริ่มต้นที่ `0.70` และผลไม่ชัดเจนใช้ `Unknown` คำสั่งเกี่ยวกับการเทรนและ `scripts/` ด้านล่างเป็นข้อมูลของชุดต้นทาง

## weights/detector.pt
- YOLO detector, 1 class `license` — ใช้หากรอบป้ายทะเบียนเพื่อ crop (Stage 1 ของ pipeline)
- เรียก: `model/weights/detector.pt`

## classify/
โมเดล 2 — vehicle-type classifier (ตวั ท่ี backend ใช: `classify.pt`)

| ไฟล์ | หน้าที่ |
|---|---|
| `classify.pt` | **โมเดลท่ี backend โหลด** — ultralytics YOLO detect, 2 คลาส: `0 = Car license plate`, `1 = Motorcycle license plate` |
| `model.pt` | (legacy) weight MobileNetV3-Small final epoch — backend ย่างไปใช `classify.pt` แล้ว |
| `best.pt` | (legacy) weight MobileNetV3-Small ของ epoch ท่ี val ด่ีสุด — backend ย่างไปใช `classify.pt` แล้ว |
| `class_map.json` | `{"0": "รถยนต", "1": "รถจักรยานยนต"}` แปล index ของ `classify.pt` เป็นภาษาไทย |
| `metrics.json` | ประวัติการเทรน + test metrics |
| `confusion_test.csv` | confusion matrix ชุด test |

- คลาส: `0 = รถยนต`, `1 = รถจักรยานยนต`
- train/valid/test crops มาจาก `dataset_vehicle/` (สร้างด้วย `scripts/build_vehicle_cls_dataset.py`)
- เทรนซ้ำ: `python scripts/train_vehicle_classifier.py --data dataset_vehicle --out-dir model/classify --epochs 20`
- ใช้งานตรง: `python scripts/classify_vehicle.py --image path.jpg` (default `--model-dir model/classify`)
- ใช้ใน pipeline: `scripts/run_pipeline.py` (default `--cls-dir model/classify`)

> หมายเหตุ: ไฟล์ในโฟลเดอร์นี้เป็น **copy สำเนา** ของ `outputs/vehicle-cls/` (ผลจากการเทรน) — ถ้าเทรนซ้ำด้วย `--out-dir model/classify` จะเขียนทับที่นี่โดยตรง

## ocr/
โมเดล 3 — Hurricane OCR v5 (LoRA adapter บน Typhoon-OCR1.5-2B) อ่านเลขป้าย+จังหวัด

| ไฟล์ | จำเป็น | หน้าที่ |
|---|---|---|
| `adapter_model.safetensors` | ✅ | LoRA weights ของ v5 (66 MB) |
| `adapter_config.json` | ✅ | r=16, alpha=32, dropout=0.05, target modules |
| `tokenizer.json` / `tokenizer_config.json` | ✅ | tokenizer (โหลดพร้อม adapter) |
| `chat_template.jinja` | ✅ | multimodal chat template |
| `processor_config.json` | ✅ | image preprocessing |

- **base model ไม่ได้เก็บไว้ในโฟลเดอร์นี้** — `adapter_config.json` ชี้ `base_model_name_or_path = scb10x/typhoon-ocr1.5-2b` → เครื่องอื่นโหลดเองจาก HF (~4 GB) หรือ download ล่วงหน้าไว้
- ใช้ใน pipeline: `scripts/run_pipeline.py` (default `--adapter model/ocr`)
- ใช้ตรง: `python scripts/inference.py --adapter model/ocr --image path.jpg`
- ต้นฉบับการเทรน (docs/info) ยังอยู่ที่ `outputs/hurricane-v5/final_adapter/` (README + training_info.json)

## ลำดับ stage ใน `scripts/run_pipeline.py`
```
--order classify-first (default):
  1. classify ภาพเต็ม      → vehicle_type + prob
  2. yolo detector         → กรอบป้าย
  3. crop                  → region ป้าย
  4. OCR (adapter ใน ocr/) → plate_number / characters / digits / province
```
