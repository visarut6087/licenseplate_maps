# ระบบอ่านป้ายทะเบียนรถ

ระบบติดตามกล้อง IP และทดสอบวิดีโอ MP4 สำหรับตรวจจับและอ่านทะเบียนรถไทย แสดงภาพสด ดูหลักฐานรายเหตุการณ์ ค้นย้อนหลัง ส่งออก CSV/XLSX และจัดตำแหน่งกล้องบนแผนที่

โครงการแยก `backend/` (Python 3.11 และ FastAPI) กับ `frontend/` (HTML/CSS/JavaScript และ Node.js static server) ใช้ REST API และ JPEG polling โดยเปิดหน้าเว็บได้โดยตรงผ่านเซิร์ฟเวอร์ของโครงการ

## Pipeline ทั้งระบบ

อัปเดตตามซอร์สโค้ดวันที่ 3 ธันวาคม 2569 ครอบคลุมกล้อง IP, MP4 Testing, การตรวจทะเบียนกลาง, การจัดเก็บหลักฐาน, ทะเบียนผู้มาติดต่อ และหน้ารายงาน

```mermaid
flowchart LR
    IP["กล้อง IP"] --> Capture["OpenCV · Capture worker"]
    MP4["ไฟล์ MP4 ที่อัปโหลด"] --> Capture
    Capture --> Preview["JPEG preview"]
    Capture --> Vision["YOLO ตรวจป้าย · Classifier · Tracking"]
    Vision --> OCR["Crop · OCR · ตรวจรูปแบบและยืนยันหลายเฟรม"]
    OCR --> Staging["results/ · หลักฐาน Full/Crop และคิว SQLite"]
    Staging -->|ทุกเหตุการณ์ที่มี plate_number| Lookup["Worker ค้นทะเบียนกลาง"]
    Lookup --> Central["Central Vehicle Registry API"]
    Central -->|ผลค้นและข้อมูลทะเบียน| Lookup
    Lookup -->|อัปเดต Event ID เดิม| Staging
    Staging -->|PostgreSQL outbox| Database["PostgreSQL · schema lpr"]
    Staging -->|Image worker · HTTPS + X-API-Key| Storage["File Storage API /api/v1"]
    Storage --> MinIO["MinIO · Full/Crop"]
    Storage -->|file_id| Staging
    Web["Frontend"] -->|REST API และ JPEG polling| API["FastAPI"]
    API -->|ภาพสดและ MP4 preview| Preview
    API -->|เหตุการณ์ ทะเบียนชั่วคราว แจ้งเตือนและสถิติ| Database
    API -->|เปิดหลักฐานด้วย file_id จาก SQL| Storage
```

| เส้นทาง | การทำงาน |
|---|---|
| เปิดเว็บและเรียก API | Windows เปิด Frontend ที่ `127.0.0.1:5173` และเรียก FastAPI ที่ `127.0.0.1:8000` ส่วน Docker เปิดเฉพาะ Frontend บน loopback และพร็อกซี `/api/*` ถึง Backend ผ่าน Unix socket ทั้งสองแบบใช้ `/api/health` ตรวจสถานะ Backend |
| กล้อง IP และ MP4 | ใช้ Detector, Classifier, Tracking และ OCR ชุดเดียวกัน กล้อง IP เลือกเฟรมตามเวลาจริงและข้ามรอบได้เมื่องาน Vision ค้าง MP4 เลือกเฟรมตามเวลาในไฟล์ Backend ทำงานต่อเมื่อเปลี่ยนหน้าเว็บระหว่างที่แหล่งภาพยังเปิดอยู่ |
| Live Monitoring และ MP4 Testing | หน้าเว็บอ่านภาพ JPEG และเหตุการณ์ล่าสุด เมื่อมีเลขทะเบียนที่กำลังตรวจ ระบบแสดง `PENDING` แล้วอัปเดตสถานะ ชื่อ หน่วยงาน และประเภทรถตาม Event ID เดิม |
| Detection Logs และ Reports & Analytics | อ่านเหตุการณ์ที่บันทึกแล้วจาก PostgreSQL รวมข้อมูล OCR ผลค้นทะเบียน และข้อมูลอ้างอิงหลักฐานตาม Event ID มุมมองประวัติรองรับผ่านเกณฑ์ รอตรวจสอบ และทั้งหมด รายงานเลือกเหตุการณ์จากกล้อง IP เป็นค่าเริ่มต้นและเลือก MP4 แยกได้ |
| Vehicle Lookup | ค้นทะเบียน ชื่อ หรือหน่วยงานผ่าน Central API และค้นประวัติจากเหตุการณ์ใน PostgreSQL เมื่อกรองด้วยกล้อง |
| Maps Management และ Camera Management | ใช้ `results/cameras.sqlite3` เก็บทะเบียนกล้องและ `camera-configs/` เก็บข้อมูลเชื่อมต่อแบบเข้ารหัส สำหรับพื้นที่ใช้ `Map/pins.sqlite3` เก็บพิกัดหมุดและอ้างอิง `area_id` จาก `lpr.areas` |
| Vehicle Registration | บันทึกทะเบียนรถผู้มาติดต่อใน `lpr.area_vehicle_registrations` และผูกกับพื้นที่ สิทธิ์เริ่มนับ 24 ชั่วโมงจากเวลาอนุมัติ และเก็บประวัติหลังหมดอายุหรือเพิกถอน |
| Area Access และ Alerts & Watchlist | เมื่อเหตุการณ์จากกล้อง IP เข้าสู่ขั้นสรุปครั้งแรก ระบบใช้ผล OCR ที่ผ่านเกณฑ์และข้อมูลกล้อง/พื้นที่ตรวจสิทธิ์เข้าพื้นที่และกฎเฝ้าระวังตามเงื่อนไข เหตุการณ์ MP4 ใช้สำหรับการทดสอบและแสดงในประวัติ |

Backend บันทึกเหตุการณ์ไปยัง PostgreSQL ฐานข้อมูล `licenseplate` ใน schema `lpr` ผ่านคิวซิงก์ ข้อมูลแหล่งภาพและการอ่าน OCR อยู่ใน `capture_sources` และ `ocr_attempts` เหตุการณ์และผลค้นทะเบียนอยู่ใน `plate_events` และ `vehicle_event_registry` ส่วนข้อมูลอ้างอิงภาพอยู่ใน `event_images` งานอัปโหลดภาพและงานค้นทะเบียนทำงานแยกกัน

เมื่อเปิด worker อัปโหลด ระบบส่งภาพเต็มและภาพป้ายผ่าน File Storage API ไป MinIO แล้วซิงก์ `storage_file_id` และ SHA-256 เข้า PostgreSQL เมื่อเปิดหลักฐานจากหน้าเว็บ Backend ใช้ข้อมูลอ้างอิงจาก SQL เปิดภาพจาก Storage และใช้ JPEG ในเครื่องเป็นสำเนาสำรองเมื่อภาพจาก Storage ยังเปิดไม่ได้

เมื่อใช้ PostgreSQL พร้อม worker อัปโหลด ระบบเก็บ JPEG สำรองใน `results/` เป็นเวลา 15 วันหลังบันทึกการอัปโหลดสำเร็จ งานล้างไฟล์ทำงานทุกชั่วโมงและดาวน์โหลดภาพจาก Storage เพื่อตรวจ SHA-256 อีกครั้งก่อนลบสำเนาในเครื่อง ภาพที่ยังส่งไม่สำเร็จหรือยังยืนยันปลายทางไม่ได้จะเก็บไว้ พาธหลักและ `storage_file_id` อยู่ใน `lpr.event_images` และ Backend ใช้อ้างอิงนี้เปิดภาพหลังสำเนาหมดอายุ

ระบบแยกประวัติ SQLite เดิมออกจากคิวซิงก์ PostgreSQL การตรวจย้อนหลังเมื่อ 27 พฤศจิกายน 2569 เคยพบประวัติเดิม 364 เหตุการณ์และภาพ 728 ไฟล์ ตัวเลขดังกล่าวเป็นผลตรวจของชุดข้อมูลในขณะนั้น ระบบเก็บคิวใน `results/index.sqlite3` และไม่ส่งประวัติเดิมขึ้น PostgreSQL หรือ Storage อัตโนมัติ

### ตั้งแต่ OCR จนถึงหน้าเว็บ

```mermaid
sequenceDiagram
    participant V as Vision / OCR
    participant Q as SQLite และผลชั่วคราว
    participant C as Central Registry
    participant S as File Storage API
    participant D as PostgreSQL
    participant A as FastAPI
    participant W as Live / Detection Logs
    V->>Q: เก็บผลอ่านและภาพ Full/Crop
    par ค้นทะเบียนเมื่อมี plate_number
        Q->>D: ซิงก์เหตุการณ์ PENDING
        Q->>C: ค้น RG_LNUMBER
        C-->>Q: ผลค้นและข้อมูลรถที่ได้รับ
        Q->>D: สรุปผลด้วย Event ID เดิม
    and อัปโหลดภาพเมื่อเปิด worker
        Q->>S: อัปโหลด JPEG ผ่าน HTTPS
        S-->>Q: file_id
        Q->>D: ซิงก์รหัสอ้างอิงและ SHA-256
    end
    W->>A: ขอรายการล่าสุดหรือประวัติ
    A->>D: อ่านเหตุการณ์และผลค้น
    A-->>W: คืนข้อมูลให้แสดง
    W->>A: ขอเปิด Full หรือ Crop
    A->>S: ดาวน์โหลดด้วย file_id
    S-->>A: JPEG สำหรับตรวจขนาดและ SHA-256
    A-->>W: คืนภาพหลักฐาน
```

1. **รับภาพและเลือกผล** กล้อง IP และ MP4 ใช้ YOLO Detector, Classifier, Tracking และ OCR ชุดเดียวกัน Backend เก็บการอ่านแต่ละครั้งแยกจากเหตุการณ์ที่เลือกบันทึก และลดเหตุการณ์ซ้ำใน Track เดียวกัน
2. **เตรียมข้อมูลทะเบียน** ตัวแยก OCR รวมหมวดอักษรกับตัวเลขและแยกจังหวัด แม้โมเดลจะคืนค่าแบบ `characters="สยท กรุงเทพมหานคร"` และ `plate_number="222"` ก็สามารถประกอบเป็น `สยท222` ได้เมื่อทั้งสองส่วนอ่านได้ชัดเจน เคสที่ได้เพียงตัวเลขจะคงผลตรวจไว้สำหรับตรวจสอบ
3. **ค้นทะเบียนกลาง** เหตุการณ์ที่มี `plate_number` เข้าคิวแม้ Classifier ไม่คืนผล จังหวัดหาย หรือ OCR เป็น `REVIEW` Worker เทียบทะเบียนหลัง normalize และแยกผล **ตรงหนึ่งรายการ**, **ไม่พบ**, **ตรงหลายรายการ** หรือ **API ขัดข้อง** ผลตรงหนึ่งรายการพร้อมชื่อจะเข้า **ผ่านเกณฑ์** ใน Detection Logs ส่วนผลตรวจ OCR เดิมอยู่ในรายละเอียด
4. **เลือกประเภทรถและบันทึก** ใช้ประเภทจาก Central เมื่อ API ส่งค่าที่รู้จัก จากนั้นใช้ประเภทจาก YOLO หรือรูปแบบ OCR ตามหลักฐาน เมื่อหลักฐานแยกไม่ได้ให้แสดง **ไม่ทราบประเภท** PostgreSQL เก็บผลค้นกับการประเมิน OCR แยกกันและเชื่อมภาพด้วย Event ID
5. **แสดงผล** Live Monitoring เรียก `/api/events?limit=100` ประมาณทุกวินาที และเติมชื่อกับหน่วยงานจาก `/api/vehicle-registry/events` โดยใช้ Event ID หน้า MP4 ใช้เส้นทางเดียวกันและกรองเฉพาะแหล่ง MP4 ส่วน Detection Logs อ่านประวัติจาก SQL เปิดที่ **ทั้งหมด** และซ่อนช่องเปอร์เซ็นต์ OCR
6. **ทะเบียนผู้มาติดต่อและแจ้งเตือน** เหตุการณ์จากกล้อง IP ที่สรุปครั้งแรกและเข้าเงื่อนไขกล้อง/พื้นที่จะนำไปตรวจสิทธิ์เข้าพื้นที่และ Watchlist เกณฑ์แสดงผลใน Detection Logs แยกจากเกณฑ์ตรวจสิทธิ์ ส่วน MP4 ใช้ทดสอบและแสดงในประวัติ

เมื่อ PostgreSQL หรือ File Storage ตอบไม่ได้ งานที่รอซิงก์ยังอยู่ในคิว SQLite ดูจำนวนงานค้างจาก `/api/health` และดูสถานะอัปโหลดแยกสำหรับภาพเต็มกับภาพป้ายในรายละเอียดเหตุการณ์

## ผล Audit ระบบวันที่ 2 ธันวาคม 2569

ตรวจ branch `v.4` ที่ commit `f8efb27c` เทียบกับระบบที่รันบน Windows และบริการภายนอกที่ตั้งไว้ใน `.env` ตัวเลขด้านล่างเป็นภาพ ณ เวลาที่ตรวจ

### ระบบที่มีและเส้นทางข้อมูล

| ส่วนระบบ | การเชื่อมต่อและหน้าที่ |
|---|---|
| Frontend และ Backend | Windows ใช้เว็บที่ `127.0.0.1:5173` เรียก FastAPI ที่ `127.0.0.1:8000` สำหรับ Docker จะเผยแพร่เฉพาะพอร์ต Frontend บน loopback และพร็อกซี `/api/*` ไป Backend ผ่าน Unix socket ใน volume ภายใน เข้าใช้งานเครื่องปลายทางผ่าน SSH tunnel ได้ |
| Live Monitoring และ MP4 Testing | Backend เปิดสตรีมกล้องหรือไฟล์ MP4 แล้วสร้าง preview และติดตามรถ งานตรวจจับทำใน Backend ส่วนหน้าเว็บขอ JPEG และผลล่าสุด การเปิดหน้าอื่นในเว็บจึงแยกจากวงจรทำงานของแหล่งภาพ |
| OCR และการยืนยันทะเบียน | Detector หาตำแหน่งป้าย จากนั้น Classifier จำแนกประเภทบนแพตช์รอบป้าย ระบบตัดภาพอ่าน OCR ตรวจรูปแบบทะเบียน จังหวัด และความสอดคล้องหลายเฟรม เหตุการณ์ที่กำลังตรวจอาจขึ้น `PENDING` ก่อนอัปเดตด้วย Event ID เดิม |
| PostgreSQL | Backend เชื่อม `10.104.7.68:5433` ฐาน `licenseplate` schema `lpr` ด้วย `verify-full` เก็บแหล่งภาพ, OCR attempts, เหตุการณ์, ผลตรวจทะเบียน, ทะเบียนชั่วคราว, แจ้งเตือน, audit และ metadata ภาพ คิว SQLite ในเครื่องช่วยพักงานซิงก์ระหว่าง PostgreSQL ขัดข้อง |
| Vehicle Lookup | Backend ค้นทะเบียนผ่าน Central Vehicle Registry API ทาง HTTPS ส่วนประวัติการตรวจพบอ่านจากข้อมูลเหตุการณ์ที่บันทึก หน้า Live และ MP4 ใช้ API ผลตรวจทะเบียนตาม Event ID เพื่ออัปเดตผลเดิม |
| Vehicle Registration และ Maps | ทะเบียน `VISITOR` อยู่ใน `lpr.area_vehicle_registrations` และเริ่มนับอายุ 24 ชั่วโมงเมื่ออนุมัติ พื้นที่อ้างอิง `lpr.areas` พิกัดหมุดพื้นที่อยู่ใน SQLite ที่ `Map/pins.sqlite3` ทะเบียนกล้องอยู่ใน `results/cameras.sqlite3` และไฟล์ข้อมูลเชื่อมต่อเข้ารหัสใน `camera-configs/` แผนที่ดึง tile จาก OpenStreetMap ส่วนค้นสถานที่ใช้ Photon |
| ตรวจสิทธิ์เข้าพื้นที่และ Alerts | เมื่อเหตุการณ์จากกล้อง IP เข้าสู่ `FINALIZED` ครั้งแรก ระบบตรวจสิทธิ์ตามกล้องและพื้นที่ที่จับคู่ และประเมิน Watchlist, สถานะเข้าพื้นที่ หรือความขัดแย้งของ OCR ตามเงื่อนไขของแต่ละประเภท หน้า Alerts ใช้ดูรายการ หลักฐาน และเปลี่ยนสถานะ ส่วนการเพิ่มหรือแก้ Watchlist มี API |
| File Storage และ Detection Logs | ภาพ JPEG Full/Crop ถูกพักในเครื่อง แล้ว image worker ส่งไป `https://10.104.4.61/api/v1/` ด้วย `X-API-Key` และตรวจใบรับรองตามค่า CA บันทึก `storage_file_id` และ SHA-256 ใน `lpr.event_images` หน้าเว็บเปิดภาพผ่าน Backend ซึ่งอ่าน Storage ก่อนและใช้ไฟล์สำรองในเครื่องได้เมื่อมีไฟล์ที่ตรวจสอบได้ |
| Reports & Analytics | รวมตัวเลขจาก PostgreSQL แยก IP Camera กับ MP4 และเปิดรายการผ่าน Detection Logs ได้ ส่งออก CSV/XLSX และพิมพ์ PDF ผ่านเบราว์เซอร์ โดย audit การส่งออกใช้แหล่งที่มา `WEB` |

API ภายในแอปใช้ขอบเขต loopback และตรวจ Host/Origin โดยไม่มีล็อกอินรายผู้ใช้ ระบบครอบด้านนอกควบคุมว่าใครเข้าถึงหน้าเว็บและ API ได้ การทดสอบส่ง Origin นอกค่าที่อนุญาตได้ HTTP 403

### ผลทดสอบกับระบบจริง

| การตรวจ | ผล |
|---|---|
| Backend และโมเดล | `/api/health` ตอบ `200 OK` PostgreSQL เป็น `READY` ทั้ง Vision และ OCR เป็น ready งานซิงก์และงานตรวจทะเบียนค้างเป็น 0 ทั้ง Registry worker และ Image worker ทำงาน |
| กล้องและหน้าจอ | พบแหล่งกล้องหนึ่งรายการ `running` และอีกหนึ่งรายการ `reconnecting` กล้องที่ทำงานส่งทั้ง `/frame` และ `/preview` เป็น JPEG ได้ หน้าเว็บ, Camera Registry, Maps และ Vehicle Registration ตอบ 200 |
| PostgreSQL | เชื่อม PostgreSQL 16 ผ่าน TLS 1.3 พบเหตุการณ์ `FINALIZED` 82 รายการ แยก IP Camera 2 และ MP4 80 ทดสอบ `INSERT` ใน `lpr.watchlists` ด้วยรายการจำลองใน transaction แล้ว rollback ตรวจซ้ำว่าไม่มีแถวทดสอบค้าง |
| Central Registry | ค้นผ่าน Vehicle Lookup ด้วยทะเบียนจำลองได้ HTTP 200 และคืนผล 0 รายการ ทดสอบอ่านสถานะทะเบียนของเหตุการณ์ด้วย `event_id` ได้ HTTP 200 ผลที่สะสมใน SQL มี `MATCHED` 4, `NOT_REGISTERED` 5 และ `REVIEW` 73 |
| ทะเบียนผู้มาติดต่อและ Alerts | พื้นที่เปิดใช้งาน 1 รายการและทะเบียนผู้มาติดต่อ `ACTIVE` 1 รายการ Alerts และ Watchlist ตอบ 200 โดยยอดแจ้งเตือนใหม่และ Watchlist เป็น 0 ไม่พบแถวใน `area_access_logs` ณ เวลาที่ตรวจ |
| File Storage และ Detection Logs | ยืนยัน TLS และสิทธิ์แอปผ่าน `GET /api/v1/me` ดาวน์โหลด Full และ Crop จากเหตุการณ์เดียวกันโดยใช้ `file_id` จาก SQL ทั้งขนาดและ SHA-256 ตรงกัน API ของ Backend ตอบ 200 พร้อม `X-Evidence-Source: storage` ทั้งสองภาพ และ CSV ของ Detection Logs มี UTF-8 BOM |
| Reports & Analytics | Traffic, ภาพรวม IP และภาพรวมสองแหล่งตอบ 200 ในการทดสอบซ้ำแบบทีละคำขอ ใช้เวลาประมาณ 2.5–4.2 วินาที ภาพรวมสองแหล่งเคยหมดเวลารอที่ 20 วินาทีหนึ่งครั้งตอนตรวจพร้อม API อื่น สาเหตุของความล่าช้ารอบแรกยังไม่ได้ยืนยัน |
| Docker และ regression | ตรวจ Compose สำหรับ production ผ่าน และยืนยัน image Backend ใช้ Unix socket ทดสอบจากอิมเมจ Backend แล้วเชื่อม PostgreSQL ผ่าน TLS 1.3 และเรียก Storage `GET /api/v1/me` ได้ ชุดทดสอบล่าสุดผ่าน Backend 193 รายการและ Frontend 6 รายการ |

### จุดที่ยังต้องยืนยัน

- ภาพทั้งหมด 164 รายการ มี `COMPLETED` 160 และ `FAILED` 4 ภาพที่ล้มเหลวเป็น Full 2 และ Crop 2 จาก MP4 โดยมีรหัส `UPLOAD_OR_VERIFICATION_FAILED` พบไฟล์สำรองทั้ง 4 ในเครื่องที่ตรวจ และทดสอบเปิดคู่ Full/Crop ที่อัปโหลดไม่สำเร็จได้ HTTP 200 พร้อม `X-Evidence-Source: local` คิวปัจจุบันไม่มีภาพรอส่งหรือกำลังส่ง
- ยังไม่มีตาราง `lpr.analytics_metric_samples` สำหรับประวัติ Online/Offline และ FPS รายงานจึงแสดง `NOT_COLLECTED` สำหรับข้อมูลส่วนนี้
- การตรวจรอบนี้ใช้เหตุการณ์และภาพที่มีอยู่แล้ว จึงยังไม่ได้วัดการสร้างเหตุการณ์ใหม่จากกล้องหรือ MP4 ไปจนถึงการอัปโหลดภาพ การอนุมัติผู้มาติดต่อ หรือการสร้าง Alert จาก Watchlist บนเซิร์ฟเวอร์ปลายทาง

## ฟังก์ชันและหน้าจอ

| เมนู | หน้า | ใช้ทำอะไร |
|---|---|---|
| Live Monitoring | `index.html` | ดูกล้อง IP แบบ 1–10 ช่อง สลับกล้อง เปิดเต็มจอ ปรับคุณภาพและอัตราขอภาพ ดู FPS จริง เวลาเฟรมล่าสุด กรอบ และทะเบียนล่าสุดของแต่ละกล้อง |
| MP4 Testing | `video.html` | อัปโหลดวิดีโอจากเครื่อง ดูภาพ ลาก timeline เพื่อ seek ตรวจผลและหลักฐานย้อนหลัง |
| Camera Management & Map | `cameras.html` | เพิ่มกล้องและข้อมูลเข้าใช้ บันทึกสถานที่และพิกัด ค้นสถานที่บนแผนที่ เลือกหมุดเพื่อเปิดภาพสด และจัดการทะเบียนกล้อง |
| Maps Management | `maps-management.html` | ดูหมุดกล้องและปักพื้นที่สำหรับลงทะเบียนรถผู้มาติดต่อ |
| Detection Logs | `detection-logs.html` | ค้นเหตุการณ์ย้อนหลังทั้งฐานข้อมูล กรอง แบ่งหน้า เปิดหลักฐานและรายละเอียด และส่งออกตามตัวกรอง |
| Vehicle Lookup | `vehicle-registry/index.html` | ค้นทะเบียน ชื่อ หน่วยงาน หรือกล้อง และดูประวัติรถ |
| Vehicle Registration | `vehicle-registry/registration.html` | ลงทะเบียนรถผู้มาติดต่อและจัดการสิทธิ์เข้าพื้นที่ชั่วคราว |
| Alerts & Watchlist | `alerts.html` | ดูรายการแจ้งเตือน หลักฐาน ประวัติการดำเนินการ และรายการเฝ้าระวัง เมื่อเตรียมฐานข้อมูลแล้ว |
| Reports & Analytics | `reports-analytics.html` | ดูสถิติจาก PostgreSQL เปิดรายการตรวจพบ และส่งออก CSV, XLSX หรือพิมพ์รายงาน |

หน้า Live Monitoring และ MP4 Testing มีตาราง **ทะเบียนล่าสุด** แสดง **ลำดับ / เวลา**, **ทะเบียน / จังหวัด / ประเภทรถ**, **ชื่อ-สกุล / หน่วยงาน** และ **แหล่งภาพ** คลิกทะเบียนเพื่อดูภาพเต็มคู่กับภาพป้าย แล้วดาวน์โหลด CSV/XLSX ได้จากแถบหัวตาราง

Dashboard และ Central Integration แสดงสถานะ **Coming Soon** ใน Sidebar

ผู้ที่เข้าถึงแอปได้สามารถใช้ทุกเมนูโดยไม่ต้องล็อกอินในแอป การส่งออกรายงานและการแก้ไข Watchlist บันทึก audit เป็นแหล่งที่มา `WEB` โดยเว้นรหัสผู้ใช้

## โครงสร้างโครงการ

| ไฟล์หรือโฟลเดอร์ | หน้าที่ |
|---|---|
| `backend/app.py` | FastAPI, REST endpoints, อัปโหลด MP4 และวงจรเริ่ม/หยุดบริการ |
| `backend/sources.py` | เปิดแหล่งภาพด้วย OpenCV, frame buffer, tracking, sampling และ workers สำหรับ vision/OCR |
| `backend/preview.py` | ย่อภาพ เข้ารหัส JPEG เก็บ cache ต่อเฟรมและจำกัดงาน encode พร้อมกัน |
| `backend/pipeline.py` | โหลดโมเดล ตรวจกรอบ จำแนกประเภทรถ ตัดภาพ และอ่านป้าย |
| `backend/ocr_postprocessing.py`, `backend/thai_plate.py`, `backend/ocr_logging.py` | แยกทะเบียนกับจังหวัด ตรวจผล Classifier และตัดสินว่าเหตุการณ์ผ่านเกณฑ์หรือควรตรวจสอบ |
| `backend/storage.py`, `backend/history_csv.py`, `backend/csv_migration.py` | บันทึกหลักฐานและ SQLite สร้าง CSV รายวัน ย้ายไฟล์เดิม และตรวจความสอดคล้อง |
| `backend/vehicle_registry/`, `frontend/vehicle-registry/`, `frontend/vehicle-owner.js` | ค้นทะเบียนกลางจากหน้าเว็บ รันคิวค้นจากเหตุการณ์ OCR และแสดงผลตาม Event ID |
| `backend/detection_logs.py`, `frontend/detection-logs.*` | API อ่านประวัติและหน้าตรวจภาพหลักฐานพร้อมตัวกรอง |
| `backend/camera_registry.py`, `backend/camera_configs.py` | ทะเบียนกล้อง เชื่อมทะเบียนกับแหล่งภาพ และเก็บข้อมูลเชื่อมต่อแบบเข้ารหัส |
| `frontend/app.js`, `frontend/live-grid.js` | หน้า Streaming/MP4 งานค้นและแสดงหลักฐาน พร้อมตัวจัดการ Grid ภาพสด |
| `frontend/cameras.js`, `frontend/sidebar.js` | หน้าแผนที่และระบบนำทางร่วมกัน |
| `model/` | Detector, Classifier, class map และ OCR ที่ Backend โหลด |
| `development/` | ชุดทดสอบ Backend/Frontend, วิดีโอทดสอบ และผลเทรนโมเดลรุ่นก่อน |

## เริ่มใช้งานบน Windows

ต้องมี Windows PowerShell 5.1 หรือ PowerShell 7, Node.js 22+, uv และพื้นที่ว่างสำหรับ PyTorch กับ OCR base model หลาย GB Frontend ใช้โมดูลมาตรฐานของ Node.js จึงเปิดได้ทันทีหลังติดตั้ง Node.js แนะนำ NVIDIA GPU สำหรับ OCR

เปิด PowerShell ที่โฟลเดอร์โปรเจกต์

| ไฟล์ dependency | ใช้สำหรับ |
|---|---|
| [requirements.txt](requirements.txt) | ชุดพัฒนา Python 3.11 รวม Backend, โมเดล และ `pytest` สำหรับ regression ติดตั้งด้วย `uv pip install --python .venv/Scripts/python.exe -r requirements.txt` |
| [backend/requirements.txt](backend/requirements.txt) | Runtime เต็มของ Backend รวม API, PostgreSQL, PyTorch, Ultralytics และ OCR ใช้โดย `setup.ps1` และ Docker |
| [backend/requirements-core.txt](backend/requirements-core.txt) | FastAPI, Pydantic, Starlette, OpenCV, PostgreSQL, TLS, HTTP client และส่งออก Excel ใช้กับ `setup.ps1 -CoreOnly` |
| [backend/requirements-ocr.txt](backend/requirements-ocr.txt) | Transformers, Hugging Face Hub, PEFT, Accelerate, safetensors และ hf-xet สำหรับดาวน์โหลดและโหลด OCR |

`setup.ps1` เลือก PyTorch CUDA 12.8 บน Windows ที่ตรวจพบ NVIDIA และดาวน์โหลด OCR base model แยกจากการติดตั้ง dependencies ส่วน Docker เลือกชุด PyTorch ตาม `compose.yaml` หรือ `compose.gpu.yaml` Frontend ใช้ Node.js 22+ และโมดูลมาตรฐานของ Node.js

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1
```

หากต้องการพัฒนาหรือทดสอบเฉพาะโครง API/UI โดยยังไม่ติดตั้งหรือดาวน์โหลดโมเดล:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1 -CoreOnly
```

โหมดนี้เปิด backend/frontend และทดสอบ REST API, การอัปโหลด, การจัดเก็บผล และ UI ได้ แต่ยังประมวลผล inference จริงไม่ได้ `/api/health` จะแสดงสถานะ artifact ที่ยังขาดอยู่

การติดตั้งแบบเต็มสร้าง `.venv` และดาวน์โหลด OCR base model กับ LoRA adapter จาก Hugging Face จึงต้องใช้อินเทอร์เน็ต ตรวจว่าไฟล์ vision checkpoint อยู่ที่ `model/weights/detector.pt` และ `model/classify/classify.pt` ตามที่ Pipeline โหลดจริง สคริปต์ดาวน์โหลด OCR ไม่ได้เตรียมสองไฟล์นี้

หลังตั้งค่า `.env` และตำแหน่งที่เก็บข้อมูลแล้ว ให้ตรวจแผนการตั้งสิทธิ์และตั้งค่าครั้งเดียวด้วยบัญชีที่จะใช้เปิด Backend คำสั่ง `Bypass` มีผลเฉพาะ PowerShell โปรเซสนั้น

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-security.ps1 -WhatIf
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup-security.ps1
```

เปิดสอง terminal ด้วยบัญชีปกติ ใช้ Ctrl+C ใน terminal ของแต่ละบริการเพื่อหยุดก่อนเปิดใหม่

```powershell
# Terminal 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-backend.ps1

# Terminal 2
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-frontend.ps1
```

- **Main 1 กล้อง IP:** http://127.0.0.1:5173/index.html ดูภาพสดจากกล้องที่เพิ่มในหน้า **จัดการกล้องและแผนที่** รองรับ RTSP/HTTP และสูงสุด 16 แหล่งภาพพร้อมกัน
- **Main 2 วิดีโอ MP4:** http://127.0.0.1:5173/video.html เลือกไฟล์จากเครื่อง
- **API docs:** http://127.0.0.1:8000/docs

กด **โหลด / ตรวจสอบโมเดล** เพื่อเตรียมทั้งสองขั้นก่อนใช้งาน เมื่อปล่อยให้โหลดตามการใช้งานจริง YOLO และ Classifier จะเริ่มเมื่อมีเฟรมส่งเข้า Vision ส่วน OCR จะเริ่มเมื่อมีภาพป้ายเข้าคิวเป็นครั้งแรก

### เส้นทางใช้งานครั้งแรก

1. เปิด [หน้าเว็บ](http://127.0.0.1:5173/) แล้วดูสถานะ API ใน Sidebar
2. ดูกล้องสดโดยเปิด **Camera Management & Map** กด **เพิ่มกล้อง IP** กรอกข้อมูลและปักหมุด แล้วเปิด **Live Monitoring** จาก Sidebar หรือจากหมุด เลือกกล้องในช่องที่ต้องการ
3. ทดสอบไฟล์โดยเปิด **MP4 Testing** กด **เลือกไฟล์ MP4** แล้วรอให้ภาพเริ่มแสดง ลาก timeline เพื่อเลื่อนไปยังเวลาที่ต้องการได้ แม้วิดีโอเล่นจบแล้ว
4. เมื่อผลตรวจปรากฏ ให้คลิกแถวเพื่อดูภาพเต็มและภาพป้ายของเหตุการณ์เดียวกัน และเริ่มดาวน์โหลดจากปุ่ม **CSV** หรือ **XLSX** ข้างรายการ

ใน **ทะเบียนล่าสุด** การคลิกทะเบียนจะตรึงภาพหลักฐานของเหตุการณ์นั้นไว้ขณะมีเหตุการณ์ใหม่เข้ามา โหลดหน้าใหม่เพื่อกลับไปติดตามรายการล่าสุด รายการในหน้าเว็บจำกัดตามที่ API ส่งมา ส่วนไฟล์ส่งออกใช้ข้อมูลที่บันทึกไว้ตามช่วงวันที่ที่ร้องขอ

ปุ่ม **ล้างรายการ** ซ่อนทะเบียนที่แสดงอยู่เฉพาะในหน้าเว็บ ไม่ลบภาพ, JSON, SQLite หรือ CSV ฝ่าย backend และรายการที่ตรวจพบหลังจากกดจะแสดงต่อตามปกติ
รายการแหล่งภาพมีปุ่ม **หยุด** (หยุดอ่านแต่ยังแสดงในรายการ) และปุ่ม **ลบ** (ลบออกจากหน้าเว็บด้วย `DELETE /api/sources/{id}/remove`) ทั้งคู่ไม่ลบผล OCR ที่บันทึกแล้วใน `results/`
ช่อง **ค้นหา** ในส่วนทะเบียนล่าสุดกรองรายการทันทีจากเลขทะเบียน จังหวัด ประเภทรถ ชื่อแหล่งภาพ หรือลำดับ ตัวกรองหน้าเว็บมีผลกับรายการที่เห็น ส่วนปุ่มดาวน์โหลดบนหน้าเว็บส่งออกทุกวันที่มีในฐานข้อมูลตาม API เดิม

## ลำดับโมเดล

| ขั้นตอน | ชื่อในโปรเจกต์ | โมเดล/ไฟล์ | หน้าที่ |
|---|---|---|---|
| 1. ตรวจหาป้าย | `detector` | YOLO `model/weights/detector.pt` | ตรวจหาป้ายด้วย `YOLO_CONF` (ค่าเริ่มต้น `0.60`) และคืนกรอบ `box` |
| 2. จำแนกประเภทรถ | `classifier` | YOLO detect `model/classify/classify.pt` | ตรวจป้ายใน **crop รอบกรอบป้าย** (ขยาย `CLASSIFY_PATCH_MARGIN` px) และคืนผล Classifier ด้วย `CLASSIFY_CONF` (ค่าเริ่มต้น `0.75`) |
| 3. แปลชื่อคลาส | `class_map` | `model/classify/class_map.json` | แปลหมายเลขคลาสของ `classify.pt` (0/1) เป็นรถยนต์/รถจักรยานยนต์ |
| 4. ตัดภาพป้าย | `crop` | ไม่ใช้โมเดลเพิ่ม | ตัดภาพด้วย `box` จากข้อ 1 โดยไม่เรียก YOLO ซ้ำ |
| 5. OCR base | `ocr-base` | `scb10x/typhoon-ocr1.5-2b` ใน `model/ocr-base` | โมเดลภาษาและภาพพื้นฐานสำหรับ OCR |
| 6. OCR adapter | `ocr` | `Rattatammanoon/hurricane-ocr-tlpr-v1-LoRA` ใน `model/ocr` | LoRA สำเร็จรูปสำหรับอ่านป้ายทะเบียนไทย ไม่มีการเทรนเพิ่ม |
| 7. ตรวจผลหลัง OCR | `parse_ocr()`, `postprocess_ocr()` | `backend/ocr_postprocessing.py` | แยกทะเบียนและจังหวัดจากข้อความหลายบรรทัด, JSON หรือ Markdown และตรวจความสอดคล้องกับผล Classifier |
| 8. ตรวจทะเบียนและบันทึกเหตุการณ์ | `vehicle_registry/event_lookup.py`, `storage.py` | `results/`, SQLite และ CSV | พักหลักฐานระหว่างค้นทะเบียน แล้วบันทึกภาพ ผล OCR และ Registry ภายใต้ Event ID เดียวกัน |

### Flow การประมวลผล

```mermaid
flowchart LR
    IP["กล้อง IP"] --> CAP["OpenCV capture worker"]
    MP4["ไฟล์ MP4"] --> CAP
    CAP -->|"กล้อง IP"| BUF["เฟรมล่าสุด"]
    BUF --> JPG["ย่อและเข้ารหัส JPEG"]
    JPG --> GRID["Live Monitoring"]
    CAP -->|"MP4"| VIDEO["ภาพและ Timeline"]
    CAP -->|"เฟรมที่เลือกตาม interval"| VQ["คิว Vision"]
    VQ --> DET["YOLO detector และ classifier"]
    DET --> TRACK["จับคู่ Track ID และวาดกรอบ"]
    DET --> CROP["ตัดภาพจากกรอบ Detector"]
    TRACK --> OQ["คิว OCR"]
    CROP --> OQ
    OQ --> OCR["Typhoon OCR และ LoRA"]
    OCR --> VALIDATE["แยกทะเบียนและจังหวัด ตรวจรูปแบบและผล Classifier"]
    VALIDATE --> SAVE["เก็บผล OCR และพักภาพหลักฐานของเหตุการณ์"]
    SAVE --> PLATE{"มี plate_number หรือไม่"}
    PLATE -->|มี| QUEUE["เข้าคิวค้นทะเบียน · PENDING"]
    QUEUE --> REG["Worker ค้นและเทียบทะเบียนแบบตรงตัว"]
    QUEUE --> WEB["ทะเบียนล่าสุดใน Live และ MP4"]
    SAVE -->|กรณีต้องยืนยันหลายเฟรม| CONFIRM["ตรวจทะเบียนและจังหวัดจากเฟรมถัดไป"]
    REG --> VERIFY["รวมผลค้นทะเบียนกับผล OCR เมื่อพร้อมสรุป"]
    CONFIRM --> VERIFY
    PLATE -->|ไม่มี| STORE["บันทึกผลใน ocr.json และ SQLite"]
    VERIFY --> STORE
    STORE --> LOCALCSV["ไฟล์ CSV ในโฟลเดอร์ผลลัพธ์"]
    STORE --> OWNER["API ผลทะเบียนตาม Event ID"]
    OWNER --> WEB
    STORE --> SQL["ซิงก์เข้า PostgreSQL"]
    SQL --> LOGS["Detection Logs และ Reports"]
```

1. **รับภาพ** แต่ละแหล่งภาพมี capture worker ของตัวเอง กล้อง IP ใช้เฟรมเดียวกันเป็นต้นทางสำหรับภาพสดและการเลือกตัวอย่างส่งเข้า Vision
2. **ตรวจกรอบและประเภทรถ** `detector.pt` หา box บนภาพเต็ม จากนั้น `classify.pt` อ่านแพตช์รอบ box ที่ขยายตาม margin เพื่อระบุประเภทรถ สุดท้ายตัดภาพป้ายสำหรับ OCR ด้วย box เดิมจาก Detector
3. **ติดตามและจัดคิว** Vision worker จับคู่กรอบกับ Track ID แยกตามแหล่งภาพ วาดกรอบลงภาพเต็ม และส่งภาพเต็มกับภาพป้ายของเฟรมเดียวกันพร้อมเวลาและผลจำแนกเข้า OCR queue
4. **อ่านและตรวจรูปแบบ** OCR worker แยกทะเบียน อักษรหมวด ตัวเลข และจังหวัด ตรวจความสอดคล้องกับ Classifier และบันทึกผลดิบแต่ละครั้ง เมื่อคัดผลเป็นเหตุการณ์ ระบบจะเก็บภาพเต็มและภาพป้ายไว้
5. **ค้นทะเบียนกลางและบันทึกผล** ทุกเหตุการณ์ที่มี `plate_number` เข้าคิวค้นโดยใช้เลขทะเบียน แม้ยังไม่ทราบจังหวัด ประเภทรถ หรือผล OCR อยู่ระหว่างตรวจสอบ Live และ MP4 แสดงสถานะ **กำลังตรวจสอบ** ระหว่างรอ เมื่อผลพร้อมสรุป Backend บันทึก `ocr.json` และ SQLite แล้วซิงก์เข้า PostgreSQL โดยใช้ Event ID และลำดับเดิม
6. **รวมข้อมูลทะเบียน** ผลที่ตรงเพียงรายการเดียวบันทึกชื่อผู้ลงทะเบียน หน่วยงาน และข้อมูลรถที่ Central ส่งมา ผลตรงหลายรายการหรือเลขทะเบียนเปลี่ยนระหว่างยืนยันจะขึ้น `REVIEW` และเว้นข้อมูลเจ้าของ หากไม่พบผลตรงให้ `NOT_REGISTERED` และหากเรียก API ไม่สำเร็จหลังลองใหม่ให้ `API_ERROR` เกณฑ์ผ่านของ OCR ยังประเมินแยกจากผลค้นทะเบียน

### เกณฑ์ตรวจจับ จำแนก และอ่านป้าย

| ค่า | ค่าเริ่มต้น | ผลต่อ Pipeline |
|---|---|---|
| `YOLO_CONF` | `0.60` | คะแนนขั้นต่ำของ Detector สำหรับรับกรอบป้าย |
| `CLASSIFY_CONF` | `0.75` | คะแนนขั้นต่ำที่ส่งให้โมเดลจำแนกรถ |
| `VEHICLE_CONFIDENCE_THRESHOLD` | `0.75` | คะแนนขั้นต่ำที่ขั้นตรวจผลใช้สำหรับยอมรับประเภทจาก Classifier กำหนดในโค้ด |
| `OCR_DISPLAY_THRESHOLD` | `0.75` | คะแนนขั้นต่ำสำหรับเกณฑ์แสดงผลเมื่อมีคะแนน OCR จริง |
| `CONSENSUS_FRAME_COUNT` | `2` เฟรม | เมื่อ OCR ไม่มีคะแนน ใช้ทะเบียนและจังหวัดที่ตรงกันจากสองเฟรมที่ตรวจผ่านติดต่อกันใน Track ID เดียวกัน |
| `INFERENCE_INTERVAL` | `0.25` วินาที | เว้นช่วงเลือกเฟรมเข้า Vision ได้สูงสุดประมาณ 4 เฟรมต่อวินาทีต่อแหล่งภาพที่ค่าเริ่มต้น แต่ละเฟรมอาจมีหลายป้าย |

### การจำแนกรถและตรวจรูปแบบทะเบียน

Detection Logs แยกผลเดิมของ Classifier และคะแนนออกจาก `ocr_structure_type` และประเภทที่เลือกสำหรับแสดงผล หากผลโมเดลขัดกับรูปแบบป้าย ผล OCR ยังเป็น `REVIEW` พร้อมเหตุผล `VEHICLE_TYPE_CONFLICT` ส่วนประเภทที่แสดงใช้ Central ได้เมื่อ Central ยืนยันได้ รูปแบบป้ายที่เข้ากับทั้งสองประเภทใช้ผล Classifier ที่ผ่านเกณฑ์เพื่อเลือกประเภท

`classify.pt` ใช้ `class_map.json` และเกณฑ์เริ่มต้น 75% เดิม เมื่อคะแนนไม่พอหรือยังเลือกคลาสไม่ได้ ระบบใช้รูปแบบป้ายจาก OCR หากแยกได้ชัดเจน ถ้า Central ตอบประเภทที่ยืนยันได้ ระบบใช้ประเภทนั้น หากหลักฐานรวมยังแยกประเภทไม่ได้ ระบบแสดง **ไม่ทราบประเภท** พร้อมเก็บ Class ID และคะแนนเดิม

ตัวตรวจรูปแบบรถยนต์รองรับพยัญชนะไทยสองตัวและเลขทะเบียน 1–4 หลัก โดยอาจมีเลขนำหน้า 1–9 ส่วนตัวตรวจรูปแบบรถจักรยานยนต์รองรับหมวดเลขนำหน้ากับพยัญชนะสองตัว และหมวดสามพยัญชนะเมื่อ OCR มีหลักฐานแยกอักษร จังหวัด และตัวเลข ข้อมูลใหม่ยืนยันจังหวัดจากรายชื่อ 77 จังหวัด โดยเทียบตรงก่อน ถ้าสะกดต่างหนึ่งตำแหน่งต้องได้คะแนนความคล้ายอย่างน้อย 75% และนำจังหวัดอันดับถัดไปอย่างน้อย 8 จุดเปอร์เซ็นต์ คะแนนนี้วัดความคล้ายของข้อความ ข้อมูลดิบและผล OCR ที่แปลงเลขไทยเพื่อเปรียบเทียบจะเก็บแยกกัน [ราชกิจจานุเบกษา](https://www.ratchakitcha.soc.go.th/DATA/PDF/2554/A/045/6.PDF) · [ข้อมูลรายจังหวัด กรมการปกครอง](https://stat.bora.dopa.go.th/new_stat/webPage/statByYear.php)

กรณีข้อมูลขาด รูปแบบนอกขอบเขต ข้อมูล OCR ขัดกัน หรือรูปแบบขัดกับ class ที่โมเดลระบุ ให้ `REVIEW` ส่วนอักขระที่ผิดชัดเจน เช่น อีโมจิ ให้ `INVALID` ผล `VALID` หมายถึงผ่านกฎรูปแบบทั่วไปเท่านั้น การตรวจนี้ไม่ยืนยันว่าทะเบียนดังกล่าวถูกออกจริงหรือป้ายจริงตรงกับรถ

คิว Vision จุ 16 งานและคิว OCR จุ 64 งาน ใช้ Vision worker หนึ่งตัวและ OCR worker หนึ่งตัวร่วมกันทุกแหล่งภาพ ภาพสดใช้บัฟเฟอร์ล่าสุดแยกจากคิวเหล่านี้ เมื่อ Preview ข้ามเฟรมเพื่อลดความหน่วง จึงไม่มีผลกับงาน OCR ที่เข้าคิวหรือบันทึกไปแล้ว

ตัวอย่างป้ายรถจักรยานยนต์สามบรรทัด `1ขฐ / กรุงเทพมหานคร / 9959` จะได้ทะเบียน `1ขฐ9959` ส่วนป้ายรถยนต์สองบรรทัด `6กล453 / กรุงเทพมหานคร` จะได้ทะเบียน `6กล453` หน้าเว็บแสดงจังหวัดในบรรทัดถัดไป ถ้าตรวจจังหวัดไม่ผ่าน ระบบเก็บ `province=null` และแสดง **ไม่พบจังหวัด** เหตุการณ์ยังเปิดได้ในมุมมอง **รอตรวจสอบ**

ใน Live Monitoring ตัวเลือก **Tracking Overlay** กำหนดว่าจะวาดกรอบจากผลตรวจโดยตรง วาดกรอบติดตามระหว่างเฟรม หรือซ่อนกรอบ กด **กรอบ** เพื่อดูเฟรมตรวจจับล่าสุดโดยตรง ภาพเต็มในหลักฐานและภาพจากหน้า MP4 ยังแสดงกรอบจากระบบ Tracking เดิม

ตัวโหลด OCR ใช้ Transformers ตาม [ตัวอย่างทางการของ Typhoon](https://huggingface.co/typhoon-ai/typhoon-ocr1.5-2b/blob/main/README.md) แล้วโหลด adapter ของโปรเจกต์เพิ่ม หากใช้ local base model ตั้ง `OCR_BASE_MODEL` เป็น path ก่อนเริ่ม backend

**ข้อจำกัด** ความถูกต้องของทะเบียน จังหวัด และประเภทรถควรตรวจจากภาพหลักฐาน รูปแบบเลขทะเบียนบางแบบใช้ได้กับรถมากกว่าหนึ่งประเภท เช่น `1กก123` จึงต้องอาศัยรูปแบบการจัดบรรทัด ผล Classifier หรือประเภทที่ Central ยืนยันเพิ่ม

### ตรวจว่าโมเดลทำงานหรือไม่

ดูสถานะจาก PowerShell ที่เครื่อง Backend

```powershell
(Invoke-RestMethod 'http://127.0.0.1:8000/api/health').models | ConvertTo-Json -Depth 5
Invoke-RestMethod 'http://127.0.0.1:8000/api/sources' |
    Select-Object name, kind, status, frames, tracking, ocr_queue, error
```

| สิ่งที่เห็น | ความหมาย |
|---|---|
| `artifacts.*=true` | พบไฟล์ที่ตรวจในเครื่อง |
| `stages.vision.ready=true` | โหลด YOLO Detector และ Classifier แล้ว |
| `stages.ocr.ready=true` | โหลด Hurricane OCR ซึ่งใช้ Typhoon Base Model และ LoRA แล้ว |
| `models.ready=true` | โมเดลทั้งสองขั้นพร้อมรับงาน |
| `frames` เพิ่ม และ `ocr_queue=0` | แหล่งภาพส่งเฟรมเข้ามาและไม่มีงาน OCR ที่รอหรือกำลังประมวลผลในขณะนั้น |
| `ocr_queue>0` | มีภาพป้ายกำลังรอหรืออยู่ระหว่าง OCR |
| เหตุการณ์ใหม่เป็น `REVIEW` พร้อมข้อความ OCR ดิบ | OCR ทำงานและส่งผลแล้ว ให้เปิดเหตุผลกับภาพหลักฐานเพื่อดูว่าข้อมูลส่วนใดไม่ผ่าน |

ถ้า OCR ยังขึ้นว่าไม่พร้อม ขณะ Vision พร้อมและยังไม่มีป้ายเข้าคิว ให้กด **โหลด / ตรวจสอบโมเดล** หรือใช้ `Invoke-RestMethod -Method Post 'http://127.0.0.1:8000/api/models/load'` เมื่อทั้งสองขั้นพร้อม ให้ทดสอบด้วย MP4 ที่เห็นป้ายชัด แล้วเปิด **Detection Logs → ทั้งหมด** เพื่อตรวจผลที่เพิ่งบันทึก

## ผลลัพธ์

```text
results/
  index.sqlite3          # เหตุการณ์ OCR และตารางผลค้นทะเบียนกลาง
  cameras.sqlite3        # ทะเบียนกล้องและพิกัด
  all.csv                # ทุกวัน เรียง order จากน้อยไปมาก
  2026-11-17.csv         # ผลฉบับสุดท้ายของวันตามเวลา Asia/Bangkok
  .csv-legacy/           # ไฟล์ต้นฉบับและรายงานการย้ายข้อมูลเมื่อมี CSV เดิม
  2026-11-17/
    ocr_attempts.jsonl   # ผล OCR แต่ละครั้ง รวมรายการที่ตัดซ้ำ
    <event-id>/
      full.jpg
      crop.jpg
      ocr.json
```

`ocr.json` เก็บผลดิบ (`raw_ocr`) ผลที่ปรับรูปแล้ว (`normalized_ocr`) ทะเบียน จังหวัด วิธีและคะแนนเทียบจังหวัด ผลและคะแนน Classifier เดิม ประเภทรถที่ยืนยันแล้ว สถานะตรวจสอบ และเส้นทางภาพหลักฐาน เวลา `detected_at` คือเวลารับเฟรมตาม Asia/Bangkok และ `media_seconds` คือตำแหน่งเวลาใน MP4 ลำดับ `order` คงอยู่หลังเริ่ม Backend ใหม่

`camera-configs/` แยกจากโฟลเดอร์ผลตรวจและเก็บข้อมูลการเชื่อมต่อแบบเข้ารหัส ส่วน `uploads/` เก็บไฟล์ MP4 ที่อัปโหลด ไฟล์ XLSX ถูกสร้างเมื่อมีคำขอดาวน์โหลด

กล้อง IP มีงาน Vision ค้างได้หนึ่งงานต่อกล้อง ส่วนงาน OCR เข้าคิวแยกกัน MP4 รอขณะงาน Vision ของเฟรมตัวอย่างยังค้างอยู่ จึงอาจเล่นช้ากว่าเวลาจริง โดยเฉพาะเมื่อคิว OCR เต็ม ตอนจบไฟล์ระบบรอให้งานค้างเสร็จ เมื่อ Seek ระบบเปลี่ยนรุ่นงานเพื่อให้ข้ามผลจากตำแหน่งก่อน Seek ที่ยังประมวลผลอยู่ ผลที่บันทึกแล้วเก็บตามเดิม

ค่าเริ่มต้น sampling คือ 0.5 วินาทีต่อเฟรมตัวอย่าง ระบบสรุปผลยืนยันหนึ่งรายการต่อ Tracking ID และกันผลซ้ำของป้ายเดียวกันข้าม Track ในแหล่งภาพเดียวกันเป็นเวลา 15 วินาที

### CSV และการย้ายข้อมูลเดิม

ไฟล์ในโฟลเดอร์ผลลัพธ์ (`results/` ตามค่าเริ่มต้น หรือโฟลเดอร์ที่กำหนดใน `RESULTS_DIR`) ใช้ UTF-8 พร้อม BOM เพื่อให้ Excel อ่านภาษาไทยได้

`all.csv` และ `YYYY-MM-DD.csv` ใช้หัวคอลัมน์เดียวกัน เรียงตาม `order` จากน้อยไปมาก วันที่ของไฟล์คำนวณจาก `detected_at` ในเขตเวลา **Asia/Bangkok** และคงเดิมเมื่อคำตอบจากทะเบียนกลางมาหลังเที่ยงคืน

คอลัมน์ต้นไฟล์คือ `order`, `detected_at`, `plate_number`, `province`, `vehicle_type`, `owner_name`, `unit_name`, `registry_status`, `source_name` และ `event_id` ถัดไปเป็นรหัสแหล่งภาพ ข้อมูล Tracking, Classifier, OCR, สถานะตรวจสอบ, `registry_checked_at`, `rg_id` และเส้นทางหลักฐาน `full_path`, `crop_path`, `json_path` ชื่อฟิลด์ใน JSON และรูปแบบ HTTP Export เดิมยังใช้ได้

เมื่อสถานะเป็น `MATCHED` ข้อมูลจากทะเบียนกลางจะถูกบันทึกใน `registry` ของ `ocr.json` และ SQLite ไฟล์ CSV เก็บ `owner_name`, `unit_name`, `rg_id`, `registered_plate`, `registry_status`, `registry_status_display` และ `registry_checked_at` จากผลฉบับสุดท้าย ชื่อกับหน่วยงานเว้นว่างเมื่อไม่มีข้อมูลยืนยัน และเวลาตรวจเว้นว่างเมื่อยังไม่ได้ค้นทะเบียน งาน `PENDING` แสดงในหน้าเว็บระหว่างรอผล

หลังบันทึกผล ระบบจะอัปเดต `all.csv` กับไฟล์ของวันที่เกี่ยวข้องตาม Event ID เดิม ใช้ล็อกร่วมระหว่างโปรเซส เขียนแบบ Atomic ทีละไฟล์ และป้องกันการตีความข้อความเป็นสูตรใน Excel หากไฟล์ถูกล็อก Backend จะลองเขียนใหม่จาก SQLite ตอนเริ่มระบบจะสร้างไฟล์กลับจาก SQLite เพื่อซ่อมการอัปเดตที่ค้าง

เมื่อเปิด Backend เวอร์ชันนี้ครั้งแรก ระบบจะสำรอง `all.csv`, `summary.csv` และ `YYYY-MM-DD/plates.csv` เดิมไว้ใน `.csv-legacy/` ภายใต้โฟลเดอร์ผลลัพธ์ แล้วตรวจสอบไฟล์ใหม่ก่อนนำไฟล์รูปแบบเดิมออกจากโฟลเดอร์หลัก รายงาน `.csv-legacy/migration-report.json` ระบุจำนวนแถวก่อนและหลัง รายการที่จับคู่ไม่ได้ และความต่างที่พบ แถวที่มีเฉพาะใน CSV เดิมยังอยู่ในไฟล์สำรอง และ Detection Logs อ่านแถวที่ยืนยัน Event ID ได้เป็นประวัติสำรอง ระบบใช้ SQLite เป็นหลักสำหรับผลที่บันทึกแล้วและเก็บคอลัมน์เพิ่มเติมที่จับคู่ได้ การย้ายข้อมูลเรียกซ้ำได้โดยไม่ค้นทะเบียนกลางย้อนหลัง

ไฟล์ CSV ในโฟลเดอร์ผลลัพธ์มีข้อมูลส่วนบุคคล ปุ่มดาวน์โหลด CSV/XLSX และเส้นทาง HTTP สำหรับเปิดไฟล์หลักฐานส่งเฉพาะข้อมูลเหตุการณ์ทั่วไป ส่วนหน้าเว็บอ่านชื่อและหน่วยงานผ่าน API ผลทะเบียนตาม Event ID

## ตั้งค่าเพิ่มเติม

ตั้ง environment ใน terminal backend ก่อนเรียก script:

```powershell
$env:MODEL_DEVICE = 'auto'          # auto / cpu / cuda / cuda:0
$env:YOLO_CONF = '0.60'             # confidence threshold ของ detector
$env:CLASSIFY_CONF = '0.75'         # confidence threshold ของ classify.pt (ประเภทรถ)
$env:CLASSIFY_PATCH_MARGIN = '20'   # ขยายแพตช์รอบกรอบป้ายก่อนส่ง classify.pt (px)
$env:OCR_BASE_MODEL_REPO = 'scb10x/typhoon-ocr1.5-2b'
$env:OCR_ADAPTER_REPO = 'Rattatammanoon/hurricane-ocr-tlpr-v1-LoRA'
$env:INFERENCE_INTERVAL = '0.5'     # ระยะห่างเฟรมตัวอย่าง วินาที
$env:OCR_DISPLAY_THRESHOLD = '0.90' # คะแนน OCR ขั้นต่ำสำหรับ Main Detection Logs
$env:PLATE_COOLDOWN = '15'          # ระยะกันผลซ้ำข้าม Track วินาที (0 = ปิด)
$env:MAX_UPLOAD_MB = '2048'
.\start-backend.ps1
```

`MODEL_DEVICE=auto` เป็นค่าเริ่มต้น: หาก `setup.ps1` พบ NVIDIA GPU จะติดตั้ง PyTorch CUDA 12.8 และใช้ `cuda` อัตโนมัติ ถ้าไม่พบ GPU หรือ CUDA ใช้ไม่ได้ โค้ดจะ fallback ไป `cpu`

กำหนด `RESULTS_DIR` เพื่อย้ายที่เก็บผลและฐานข้อมูล และ `CAMERA_CONFIGS_DIR` เพื่อย้ายไฟล์ตั้งค่ากล้อง ตั้ง `OCR_BASE_MODEL` เป็น path ของ base model ที่เตรียมไว้เองเมื่อจำเป็น

หลัง restart ใช้ **เชื่อมต่อ** ที่กล้องที่บันทึกไว้ รหัสทะเบียนกล้องยังเหมือนเดิม แต่การเชื่อมต่อครั้งใหม่ได้ Source ID ใหม่ ผล OCR เก่ายังคงอ้างอิง Source ID ที่บันทึกตอนตรวจพบ

Backend รับคำขอจากเครื่องที่รันระบบและตรวจ Host กับ Origin หากเปลี่ยนพอร์ตของ API ให้ตั้ง `localStorage.setItem('plate_api_url', 'http://127.0.0.1:8000')` ให้ตรงกับพอร์ตใหม่แล้ว refresh

## ย้ายโปรเจกต์ไปเครื่องเซิร์ฟเวอร์

### Docker Compose บน Linux

ใช้ Docker Engine และ Compose v2.30 ขึ้นไป Frontend ให้บริการ HTML/CSS/JS และรับคำขอที่พอร์ต loopback ของเซิร์ฟเวอร์ Backend มีเฉพาะ Unix socket ใน volume ภายในที่ Frontend ใช้ส่งต่อ `/api/*` คอนเทนเนอร์ทั้งสองมีเครือข่ายแยกกัน และ Backend เป็นบริการเดียวที่อ่าน `.env` และไฟล์ TLS ของระบบภายนอก

โค้ดชุด Docker ล่าสุดอยู่ที่ branch `v.5` การ clone จาก Git ต้องเตรียม `model/classify/classify.pt` เพิ่มก่อน build หรือใช้ชุด deploy ที่สร้างจากเครื่องต้นทางซึ่งมีไฟล์นี้แล้ว

| กลุ่มไฟล์ | วิธีจัดการตอนย้าย |
|---|---|
| `backend/`, `frontend/`, `docker/`, `compose*.yaml` | ซอร์สบริการ, Dockerfiles, ตัวช่วย TLS และ SQL สำหรับผู้ดูแลฐานข้อมูล อยู่ในชุด deploy |
| `model/weights/detector.pt`, `model/classify/classify.pt`, `model/classify/class_map.json`, `model/ocr/` | โมเดลที่ใช้จริงถูกบรรจุในอิมเมจ Backend ตัวสร้างชุด deploy จะตรวจว่า `classify.pt` ที่เก็บในเครื่องมีอยู่ |
| `model/ocr-base/` | ดาวน์โหลดลง Docker volume บนเซิร์ฟเวอร์ หรือ mount จากโฟลเดอร์ที่เตรียมไว้ด้วย `compose.ocr-offline.yaml` |
| `.cache/` และ cache ภายในโฟลเดอร์โมเดล | Docker และเครื่องมือดาวน์โหลดสร้างใหม่ ชุด deploy ข้ามแคชเหล่านี้ |
| `results/`, `uploads/`, `camera-configs/`, `Map/` | ข้อมูล runtime แยกจากชุด deploy สำรองเฉพาะข้อมูลที่ต้องย้ายและเก็บใน volumes ของ Backend |
| `.env`, CA ของ PostgreSQL/Storage, คีย์เข้ารหัสกล้อง | ส่งเข้าเครื่องปลายทางแยกจากชุด deploy ค่าในไฟล์ `.env.example` เป็นตัวอย่าง |
| `development/tests/`, `development/videos/`, `development/model-classify/`, `development/VERIFICATION.md` | ชุดทดสอบ วิดีโอ และเอกสารหรือโมเดลรุ่นก่อน เก็บแยกจาก build context |
| `setup*.ps1`, `start-*.ps1`, `startup-common.ps1`, `.venv/`, `.python/` | ใช้กับการติดตั้งและรันแบบตรง โฟลเดอร์ Python ในเครื่องไม่ต้องส่งขึ้น Linux |

1. จาก checkout บนเครื่องต้นทาง สร้างชุด deploy แล้วส่งไปเซิร์ฟเวอร์ SSH โดยแทน `user@server` ด้วยปลายทางจริง

   ```powershell
   .\.venv\Scripts\python.exe docker/package-production.py
   Get-FileHash dist/licenseplate-maps-production.tar.gz -Algorithm SHA256
   scp dist/licenseplate-maps-production.tar.gz user@server:~/
   ```

2. บน Linux สร้างไดเรกทอรีของบริการ แตกไฟล์ และเตรียมค่าตั้ง

   ```sh
   mkdir -p "$HOME/licenseplate-maps"
   tar -xzf "$HOME/licenseplate-maps-production.tar.gz" -C "$HOME/licenseplate-maps"
   cd "$HOME/licenseplate-maps"
   umask 077
   test -f .env || cp .env.example .env
   mkdir -p .docker-secrets
   test -f .docker-secrets/camera.key || openssl rand -out .docker-secrets/camera.key 32
   sudo chown 10001:10001 .docker-secrets/camera.key
   sudo chmod 0400 .docker-secrets/camera.key
   ```

   ใส่ค่าฐานและ File Storage API เดิมใน `.env` แล้วเปิดและกำหนดพาธทั้งสามในส่วน Docker ของไฟล์ ได้แก่ `LPR_POSTGRES_CA_FILE`, `LPR_STORAGE_CA_FILE` และ `LPR_CAMERA_KEY_FILE` ให้ UID `10001` ของ Backend อ่านไฟล์ที่ mount ได้ ใช้ชื่อ DNS หรือ IP ที่ตรงกับใบรับรอง PostgreSQL เมื่อใช้ `verify-full` ตั้ง `ALERTS_ENABLED=false` ไว้ก่อนถ้าฐานปลายทางยังไม่มีตารางหรือ grants ของโมดูล หากย้ายจาก Linux เดิม ให้นำคีย์เข้ารหัสกล้องเดิมมาด้วยเพื่อเปิดข้อมูลที่เคยบันทึก

3. สร้างอิมเมจ ตรวจการเข้าถึงฐานและ Storage จาก Backend แล้วเปิดทั้งสองบริการ

   ```sh
   docker compose -f compose.yaml -f compose.production.yaml config --quiet
   docker compose -f compose.yaml -f compose.production.yaml build backend frontend
   docker compose -f compose.yaml -f compose.production.yaml run --rm --no-deps backend python -m backend.postgres_preflight
   docker compose -f compose.yaml -f compose.production.yaml run --rm --no-deps backend python -m backend.storage_api
   docker compose -f compose.yaml -f compose.production.yaml run --rm --no-deps backend python -m backend.download_models --base-only
   docker compose -f compose.yaml -f compose.production.yaml up -d --wait
   docker compose -f compose.yaml -f compose.production.yaml ps
   curl -fsS http://127.0.0.1:5173/api/health
   ```

เปิดผ่าน SSH tunnel ด้วย `ssh -N -L 5173:127.0.0.1:5173 user@server` แล้วเข้า `http://127.0.0.1:5173/` หากกำหนด `LPR_HTTP_PORT` ให้เปลี่ยนพอร์ตปลายทางของ tunnel ตามนั้น PyTorch ใช้ CPU เป็นค่าเริ่มต้น สำหรับเซิร์ฟเวอร์ NVIDIA ที่มี Container Toolkit ให้เพิ่ม `-f compose.gpu.yaml` ในคำสั่ง Compose

#### ใช้ OCR Base Model ที่เตรียมไว้บนเซิร์ฟเวอร์

ถ้าเซิร์ฟเวอร์ดาวน์โหลดโมเดลจาก Hugging Face ไม่ได้ ให้ส่งเฉพาะไฟล์โมเดลจริงใน `model/ocr-base/` ไปวางบนเครื่องปลายทาง เช่น ใช้ `rsync -a --exclude '.cache/' model/ocr-base/ user@server:~/licenseplate-maps/model/ocr-base/` จาก Linux หรือ WSL โฟลเดอร์และไฟล์ในนั้นต้องอ่านได้โดย UID `10001` ของ Backend

ใช้ overlay ด้านล่างแทนขั้นดาวน์โหลด `backend.download_models --base-only` ทั้ง PostgreSQL, File Storage และ Central API ยังใช้ปลายทางตามค่า `.env`

```sh
docker compose -f compose.yaml -f compose.production.yaml -f compose.ocr-offline.yaml config --quiet
docker compose -f compose.yaml -f compose.production.yaml -f compose.ocr-offline.yaml up -d --wait
curl -fsS http://127.0.0.1:5173/api/health
```

Overlay จะ mount โฟลเดอร์โมเดลแบบอ่านอย่างเดียวที่ `/app/model/ocr-base` โดยใช้ `./model/ocr-base` บนเครื่อง Docker host เป็นค่าเริ่มต้น ถ้าวางไว้ที่ตำแหน่งอื่น ให้ตั้ง `LPR_OCR_BASE_DIR` ก่อนเรียก Compose

หากนำข้อมูลเดิมไปด้วย ให้หยุด Backend ต้นทางก่อนสำรอง SQLite และคิวใน `results/` จากนั้นกู้ไปที่ volumes ที่ตรงกับ `results`, `uploads`, `camera_configs` และ `map_data` ก่อนเปิด Backend ปลายทาง ใช้สำเนาที่ตรงกับฐาน PostgreSQL และ File Storage เดิม ทดสอบกล้องจริงและ MP4 หนึ่งรายการก่อนสลับระบบ ตรวจว่าคิวหายค้าง ภาพ Full/Crop เปิดได้ และรายงานเห็นเหตุการณ์ใหม่

ข้อมูลเชื่อมต่อกล้องที่เข้ารหัสด้วย Windows DPAPI เปิดได้จากบัญชี Windows ต้นทาง หลังนำทะเบียนกล้องไป Linux ให้เปิด **แก้ไขข้อมูลกล้อง** แล้วกรอก URL ชื่อผู้ใช้ และรหัสผ่านใหม่ในรายการเดิม วิธีนี้รักษา Camera ID และพิกัด จากนั้นเชื่อมต่อกล้องอีกครั้ง

### PostgreSQL 16 สำหรับตรวจความพร้อม

โปรไฟล์ `postgres` เปิด PostgreSQL บนเครือข่ายภายใน Compose ที่ `postgres:5432` และกำหนดให้การเชื่อมต่อ TCP ใช้ TLS รันคำสั่งต่อไปนี้สำหรับ instance ใหม่บน Linux ที่มี OpenSSL

```sh
sh docker/create-postgres-tls.sh
docker compose --profile postgres up -d --wait
```

ไฟล์รหัสผ่านและใบรับรองอยู่ใน `.docker-secrets/` สคริปต์สร้าง CA เฉพาะ instance และใบรับรองสำหรับชื่อ `postgres` เก็บไฟล์ CA private key เป็นความลับ สำหรับเซิร์ฟเวอร์ที่มี PostgreSQL อยู่แล้ว ให้ใช้ host, port และ CA ของระบบนั้น

ก่อนรัน preflight ให้ผู้ดูแลจัดเตรียม schema `lpr` และบัญชี `lpr_backend` ใน PostgreSQL แล้วตั้ง `DB_HOST=postgres`, `DB_PORT=5432`, `DB_NAME=licenseplate`, `DB_SCHEMA=lpr`, `DB_USER=lpr_backend` และ `DB_PASSWORD` ของบัญชีนั้นใน `.env` สำหรับ PostgreSQL ที่มากับ Compose ใช้คำสั่งนี้

```sh
docker compose run --rm --no-deps \
  -v "$PWD/.docker-secrets/postgres-ca.pem:/run/postgres-ca.pem:ro" \
  -e DB_SSLROOTCERT=/run/postgres-ca.pem backend python -m backend.postgres_preflight
```

ระบบบน Linux ใช้ MP4 และการเชื่อมกล้องชั่วคราวได้ตามข้อจำกัด DPAPI ด้านล่าง

### เปิด TLS บน PostgreSQL Compose ที่มีอยู่

บนเซิร์ฟเวอร์ PostgreSQL ให้วาง `compose.postgres-tls.yaml` และสคริปต์ทั้งสองไฟล์ใน `docker/` ไว้ข้าง Compose เดิมที่มีบริการ `postgres` ใช้ไฟล์ฐานและชื่อ Compose project เดิมทุกครั้งเพื่อใช้ volume ของฐานข้อมูลเดิม ขั้นตอนนี้จะสร้าง container PostgreSQL ใหม่และตัดการเชื่อมต่อที่เปิดอยู่ช่วงสั้น ๆ

```sh
sh docker/create-postgres-tls.sh --existing-server 10.104.7.68
docker compose -f compose.yaml -f compose.postgres-tls.yaml config --quiet
docker compose -f compose.yaml -f compose.postgres-tls.yaml up -d --no-deps postgres
```

แทน `compose.yaml` ด้วยชื่อไฟล์ฐานที่ใช้บนเซิร์ฟเวอร์จริง และระบุ `-p` เดิมด้วยหากเคยตั้งไว้ ตัวเลือก `--existing-server` สร้างใบรับรองที่ตรงกับ IP หรือ hostname ที่ระบุ และใช้บัญชี รหัสผ่าน volume และกฎ `pg_hba.conf` ของเซิร์ฟเวอร์เดิม

ส่งเฉพาะไฟล์ `.docker-secrets/existing-postgres/postgres-ca.pem` ให้เครื่อง backend แล้วตั้ง `DB_HOST=10.104.7.68`, `DB_PORT=5433`, `DB_SSLMODE=verify-full` และ `DB_SSLROOTCERT` ให้ชี้ไปยังไฟล์ CA ในเครื่องหรือ container ที่รัน preflight จากนั้นตรวจด้วย `python -m backend.postgres_preflight` การตั้งค่านี้เปิด TLS ให้ client ที่กำหนด `verify-full` ส่วนการบังคับ TLS สำหรับ client ทุกตัวใช้กฎ `pg_hba.conf` ของเซิร์ฟเวอร์

ตรวจข้อมูลและสิทธิ์ก่อนย้ายประวัติด้วย `python -m backend.postgres_import` คำสั่งนี้แสดงจำนวนแถวและ SQL สำหรับสิทธิ์ที่ยังขาด ให้ผู้ดูแลตรวจและให้สิทธิ์ใน `lpr` ก่อนทดสอบย้าย เมื่อพร้อมย้ายจริงให้หยุด backend ที่เขียน SQLite ก่อนใช้ `python -m backend.postgres_import --apply` การ import คง Event ID และไฟล์ภาพเดิม ใช้เลข Event ของ PostgreSQL และเก็บลำดับ SQLite ไว้ใน metadata การ import ประวัติแยกจากการสลับ runtime database

หลัง import ประวัติและให้สิทธิ์ `UPDATE` กับ `lpr_backend` บน `capture_sources`, `registered_plates`, `plate_events`, `vehicle_event_registry`, `event_images` และ `ocr_attempts` แล้ว ให้ตั้ง `DB_ENGINE=postgresql` และ `DB_USER=lpr_backend` ใน `.env` จากนั้นเปิด backend ใหม่ ตรวจ `postgresql=READY` และ `pending_database_sync` ที่ `/api/health` ในโหมดนี้ API และ CSV อ่านเหตุการณ์จาก PostgreSQL ส่วนงานที่ยังส่งไม่สำเร็จจะพักในคิวในเครื่องและส่งซ้ำเบื้องหลัง

หากเปิด backend ผ่าน Docker ให้ตั้ง `LPR_POSTGRES_CA_FILE` เป็นพาธบนเครื่อง Docker host ของไฟล์ CA สาธารณะ และใช้ `docker compose -f compose.yaml -f compose.postgres-client.yaml up -d --build` เพื่อ mount เฉพาะไฟล์ CA

### เชื่อม File Storage API สำหรับภาพหลักฐาน

ตั้งค่าใน `.env` ตามปลายทางปัจจุบัน

| ตัวแปร | ค่าและหน้าที่ |
|---|---|
| `LOG_IMAGE_UPLOADS_ENABLED` | ตั้ง `true` เพื่อเปิดงานอัปโหลดและให้ Backend อ่านภาพจาก Storage |
| `LOG_IMAGE_UPLOADS_API_URL` | `https://10.104.4.61` โดย Backend อัปโหลดผ่าน `POST /api/v1/files` |
| `LOG_IMAGE_UPLOADS_CA_FILE` | `ca.crt` สำหรับตรวจใบรับรอง HTTPS |
| `LOG_IMAGE_UPLOADS_ROOT` | ค่าเริ่มต้น `licenseplate_maps` จากโค้ด |
| `LOG_IMAGE_UPLOADS_KEY` | คีย์ที่ Backend อ่านจาก `.env` และส่งผ่าน header `X-API-Key` |

ตั้ง `LOG_IMAGE_UPLOADS_APPLICATION_SLUG` เมื่อต้องการตรวจว่า API key ผูกกับแอปที่กำหนด

ใช้ `python -m backend.storage_api` เพื่อตรวจ TLS และสิทธิ์จาก `GET /api/v1/me` ก่อนตั้ง `LOG_IMAGE_UPLOADS_ENABLED=true` และเปิด backend ใหม่ ระบบส่งภาพ JPEG ทีละไฟล์ผ่าน multipart พร้อม `X-API-Key` เก็บ `file_id` ไว้ใน PostgreSQL และตรวจ SHA-256 เมื่อดาวน์โหลดกลับ โฟลเดอร์ที่ส่งให้ API เริ่มที่ `detection/` หรือ `review/` ภายใต้ root ของแอป การเปิด worker จะเริ่มจากภาพที่ตรวจจับหลังเปิดใช้งาน ส่วนภาพย้อนหลังยังพักไว้ในเครื่อง

| คำขอจาก Backend ไป File Storage | ข้อมูลและผลที่ใช้ |
|---|---|
| `GET /api/v1/me` | ตรวจว่า API key ผูกกับแอปและมีสิทธิ์อ่าน/อัปโหลด |
| `POST /api/v1/folders` | ส่ง JSON `{"path":"detection/full_images/2026-12-03"}` ตามระดับโฟลเดอร์ที่ต้องสร้าง ถ้าปลายทางแจ้งว่าซ้ำ จะใช้ `GET /api/v1/folders` ยืนยันพาธ |
| `POST /api/v1/files` | ส่ง JPEG ใน `file` พร้อม `folder` และ `external_reference` ระบบรับ `file_id` เมื่อสถานะเป็น `READY` และข้อมูลตอบกลับตรงกับภาพที่ส่ง |
| `GET /api/v1/files/{file_id}/download` | อ่านภาพผ่าน Backend เพื่อตรวจขนาดและ SHA-256 หรือคืนภาพให้หน้าเว็บ |

งานอัปโหลดจัด Full Image ไว้ใต้ `full_images/` และ Crop ใต้ `plate_crops/` แยกตามวัน ตั้ง `LOG_IMAGE_UPLOADS_API_URL` เป็น HTTPS origin ของบริการ ส่วน `/portal/` ใช้เปิดหน้าเว็บของ File Storage

หากต้องการส่งเฉพาะชุดภาพย้อนหลังที่เตรียมไว้ ให้ใช้ `python -m backend.storage_api --queue-manifest <path-to-manifest.json>` คำสั่งตรวจ TLS และบัญชีแอปก่อน จากนั้นตรวจ path และ SHA-256 เทียบกับ PostgreSQL และไฟล์ในเครื่อง แล้วเพิ่มเฉพาะภาพที่ระบุใน manifest เข้าคิว

### ติดตั้งโดยตรง

รัน setup.ps1 ที่เครื่องปลายทางเพื่อสร้าง .venv ใหม่ในโฟลเดอร์โปรเจกต์
สคริปต์หา root จากตำแหน่งไฟล์สคริปต์และเรียก Python ใน .venv โดยตรง จึงไม่ต้องเรียก Activate.ps1
หากมี .venv ที่คัดลอกมาจากเครื่องอื่น ให้ย้ายออกก่อนรัน setup

บน Linux ใช้ PowerShell 7 (pwsh) พร้อม uv และ Node.js แล้วรันคำสั่งจาก root ของโปรเจกต์

    pwsh -NoProfile -File ./setup.ps1
    pwsh -NoProfile -File ./start-backend.ps1
    # In a separate terminal
    pwsh -NoProfile -File ./start-frontend.ps1

การติดตั้งบน Windows ใช้ DPAPI โดยค่าเริ่มต้น บน Linux ให้กำหนด `CAMERA_CREDENTIAL_KEY_FILE` เป็นพาธไฟล์คีย์ 32 ไบต์ หรือใช้ Compose production ที่ mount ไฟล์ให้ตามขั้นตอนด้านบน

Backend เริ่มที่ 127.0.0.1:8000 ใช้ `UVICORN_PORT` เพื่อเปลี่ยนพอร์ต
ตรวจการตอบสนองที่ /api/health บนพอร์ต backend และหน้าเว็บที่ http://127.0.0.1:5173/
การเข้าถึงจากเครื่องอื่นใช้เส้นทางที่ตั้งไว้สำหรับ deployment เช่น SSH tunnel หรือระบบครอบด้านนอก สำหรับการติดตั้งที่ใช้ระบบครอบ ให้กำหนดกฎการเข้าถึงที่ระบบครอบทั้งหน้าเว็บและ API เพราะคนที่เข้าถึงแอปได้สามารถดูรายงาน เปิดภาพหลักฐาน และจัดการข้อมูลจากหน้าเว็บได้โดยไม่ต้องล็อกอินอีกครั้ง

### ตรวจการเริ่มระบบบน Windows

```powershell
Get-NetTCPConnection -State Listen -LocalPort 8000,5173 -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess
Invoke-RestMethod 'http://127.0.0.1:8000/api/health'
```

หากพอร์ตถูกใช้งาน ให้ตรวจ `OwningProcess` และหยุดเฉพาะบริการที่คุณเปิดไว้เอง หากเปลี่ยนพอร์ต Backend ให้ตั้ง `UVICORN_PORT` ใน terminal ทั้งสองและตั้ง API URL ในเบราว์เซอร์ให้ตรงกัน Frontend เปิดต่อได้เมื่อ Backend ยังไม่พร้อม

หากขึ้น `Unsafe access permissions` ให้ใช้ `setup-security.ps1 -WhatIf` ตรวจแผนก่อนตั้งสิทธิ์ หากสคริปต์พบเจ้าของรายอื่นหรือสิทธิ์ที่เคยเพิ่มเอง ให้ตรวจรายการนั้นกับเจ้าของหรือผู้ดูแลก่อน หากขึ้น `cannot read and write` ให้ตรวจสิทธิ์ของบัญชีที่ใช้เปิดระบบ พื้นที่ว่าง และโปรแกรมที่ล็อกไฟล์ บน Linux ใช้ PowerShell 7, Python 3.11 ผ่าน uv และ Node.js 22+ แล้วใช้สิทธิ์ของระบบไฟล์เพื่อให้บัญชีที่รันบริการอ่านเขียนโฟลเดอร์ข้อมูลได้อย่างเหมาะสม

## REST API

บน Windows แบบรันตรง ให้เรียก FastAPI ที่ `http://127.0.0.1:8000` ส่วน Docker ให้เรียก `/api/…` ผ่าน URL ของ Frontend ซึ่งส่งต่อผ่าน Unix socket เปิดสัญญา API ที่ `/docs` และ `/openapi.json` เมื่อเข้าถึงพอร์ต Backend โดยตรง

JSON ใช้ UTF-8 วันในตัวกรองใช้ `YYYY-MM-DD` และการจัดกลุ่มประวัติกับรายงานใช้เวลา Asia/Bangkok ใช้ `limit` และ `offset` เมื่อ endpoint รองรับ รหัส `source_id`, `camera_id`, `event_id` และ `registration_id` มาจากข้อมูลคนละส่วน ให้ใช้รหัสจาก response ของโมดูลนั้น

### ระบบ แหล่งภาพ ทะเบียนล่าสุด และรายงาน

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/health` | ตรวจ `status`, `models`, `postgresql`, `registry_worker`, `pending_database_sync`, `image_worker` และ `upload_queue` |
| POST | `/api/models/load` | โหลดโมเดล / ลองโหลดใหม่ |
| POST | `/api/cameras` | JSON `{ "name": "ทางเข้า", "url": "rtsp://..." }` |
| POST | `/api/videos` | multipart ฟิลด์ `file` หนึ่งไฟล์ MP4 ค่าเริ่มต้นจำกัด `2048` MiB ตอบ `201` เมื่อสร้างแหล่งภาพสำเร็จ |
| GET | `/api/sources` | แหล่งภาพและสถานะ ไม่คืนรหัสผ่านกล้อง |
| DELETE | `/api/sources/{id}` | หยุดแหล่งภาพ |
| DELETE | `/api/sources/{id}/remove` | ลบแหล่งภาพออกจากรายการและเก็บผลตรวจเดิม |
| POST | `/api/sources/{id}/seek` | เลื่อน MP4 ด้วย JSON `{ "seconds": 120.5 }` |
| GET | `/api/sources/{id}/frame` | JPEG ล่าสุด |
| GET | `/api/sources/{id}/preview?profile=medium&after=0&view=live` | JPEG Preview พร้อม `X-Frame-Sequence` และ `X-Frame-Timestamp` (Unix ms) ใช้ `view=tracking` เพื่อดูเฟรมตรวจจับ ตอบ `204` เมื่อยังไม่มีเฟรมใหม่หรือ encode ไม่ว่าง และ `503` เมื่อไม่มีภาพพร้อมใช้ |
| GET | `/api/events?source_id=...&limit=100` | เหตุการณ์ล่าสุดเรียงจากใหม่ไปเก่า รองรับ `source_id` และ `limit` รวมสถานะ `PENDING` |
| GET | `/api/results/{path}` | ภาพหลักฐาน, JSON หรือ CSV โดย JSON และ CSV ส่งเฉพาะข้อมูลเหตุการณ์ทั่วไป |
| GET | `/api/export.csv?day=2026-11-17` | CSV รายวัน หรือทั้งหมดเมื่อไม่ระบุวัน |
| GET | `/api/export.xlsx?day=2026-11-17` | Excel รายวัน หรือทั้งหมดเมื่อไม่ระบุวัน ใช้ข้อมูลชุดเดียวกับ CSV |
| GET | `/api/analytics/traffic` | API สถิติการตรวจพบรุ่นเดิม |
| GET | `/api/analytics/v2/report` | รายงานจาก PostgreSQL รองรับ `template`, ช่วงวันที่, `period`, `comparison`, `source_type` และตัวกรองกล้อง พื้นที่ หรือสถานะ |
| POST | `/api/analytics/v2/export/{csv\|xlsx\|print}` | รับตัวกรองใน JSON แล้วส่งออก CSV, XLSX หรือข้อมูลสำหรับหน้าพิมพ์ |
| GET | `/api/detection-logs/report-events` | ดูเหตุการณ์จากรายงานในหน้า Detection Logs |

### Vehicle Lookup และผลค้นตามเหตุการณ์

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/vehicle-registry/advanced-search` | ใช้ `search_type=plate\|name\|unit\|camera` กับ `q` ค้นทะเบียนผ่าน Central ส่วนชื่อ หน่วยงาน และกล้องค้นจากประวัติ |
| GET | `/api/vehicle-registry/vehicle-detail` | ใช้ `reference` จาก advanced search เปิดรายละเอียด รองรับ `include_central=false` สำหรับอ่านประวัติ |
| GET | `/api/vehicle-registry/history-evidence/{event_id}/{kind}` | เปิด `full` หรือ `crop` ที่สัมพันธ์กับ `reference` จากผลค้น |
| GET | `/api/vehicle-registry/events` | อ่านผลที่บันทึกตาม `event_id` ส่งพารามิเตอร์ซ้ำได้สูงสุด 120 รายการ คืนสถานะและ `owner` เมื่อพบทะเบียน |
| POST | `/api/vehicle-registry/events/{event_id}/retry` | เข้าคิวค้นใหม่เมื่อสถานะรองรับ ตอบ `202` เมื่อเข้าคิว และ `409` เมื่อค้นซ้ำไม่ได้ |
| GET | `/api/vehicle-registry/search` | ค้น Central ด้วย `plate` และ `offset` |
| POST | `/api/vehicle-registry/search` | ค้น Central ด้วย JSON `{"plate":"กษ353","offset":0}` |
| POST | `/api/vehicle-registry/detail` | เปิดผลเดิมด้วย JSON `plate`, `reference` จาก search route และ `offset` |
| GET | `/api/vehicle-registry/{rg_id}/{kind}` | เปิด `image`, `license` หรือ `tax` เมื่อมี credential และผลค้นอนุญาตให้อ่านไฟล์ |

### Vehicle Registration และ Maps

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/vehicle-registry/temporary` | รายการผู้มาติดต่อ กรองด้วย `q`, `area_id`, `status`, `limit`, `offset` |
| POST | `/api/vehicle-registry/temporary` | สร้างคำขอ `PENDING` ด้วย `area_id`, `owner_name`, `plate_number`, `province`, `vehicle_type`, `vehicle_brand`, `vehicle_color`, `unit_name`, `visit_purpose` และ `contact_person` |
| GET | `/api/vehicle-registry/temporary/{registration_id}` | อ่านรายละเอียดทะเบียนผู้มาติดต่อหนึ่งรายการ |
| POST | `/api/vehicle-registry/temporary/{registration_id}/{action}` | ใช้ `approve`, `reject` หรือ `revoke` พร้อม JSON `{"reason":"ตรวจสอบเอกสารแล้ว"}` สิทธิ์เริ่ม 24 ชั่วโมงเมื่ออนุมัติ |
| GET | `/api/vehicle-registry/temporary/area-map` | อ่านพื้นที่ใน PostgreSQL กับหมุดที่บันทึกใน SQLite |
| POST | `/api/vehicle-registry/temporary/area-map` | ใช้ `latitude`, `longitude` และระบุ `area_id` ของพื้นที่เดิมหรือ `name` สำหรับสร้างพื้นที่ใหม่ |

ทะเบียนกล้องใช้ [Camera Registry API](#จัดการกล้องและแผนที่) ส่วนตัวกรองประวัติ การส่งออก และภาพหลักฐานใช้ [Detection Logs API](#ค้นประวัติและดูหลักฐาน)

### Alerts & Watchlist API

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/alerts/summary` | จำนวนรายการใหม่ จำนวนรายการใหม่ระดับสูง และ revision ล่าสุด |
| GET | `/api/alerts` | ค้นด้วย `severity`, `status`, `limit`, `offset` |
| GET | `/api/alerts/{alert_id}` | รายละเอียดแจ้งเตือน |
| GET | `/api/alerts/{alert_id}/actions` | ประวัติการดำเนินการ |
| GET | `/api/alerts/{alert_id}/evidence/{kind}` | เปิดภาพ `full` หรือ `crop` |
| POST | `/api/alerts/{alert_id}/{action}` | ใช้ `acknowledge`, `investigate`, `resolve`, `dismiss` หรือ `false-positive` พร้อม `reason` ตามกฎของแต่ละสถานะ |
| GET | `/api/watchlists` | ดูรายการเฝ้าระวังด้วย `limit` และ `offset` |
| POST | `/api/watchlists` | สร้างรายการด้วย `plate_number`, `province`, `category`, `priority`, `reason` และ `valid_from` เลือกกำหนดพื้นที่ กล้อง หรือเวลาสิ้นสุดได้ |
| PUT | `/api/watchlists/{watchlist_id}` | อัปเดตด้วย JSON รูปแบบเดียวกับตอนสร้าง |
| POST | `/api/watchlists/{watchlist_id}/deactivate` | ปิดใช้งานรายการ ต้องส่ง JSON ที่มี `reason` |

### ตัวอย่างคำขอและสถานะ HTTP

```powershell
curl.exe http://127.0.0.1:8000/api/health
curl.exe "http://127.0.0.1:8000/api/events?limit=5"
curl.exe "http://127.0.0.1:8000/api/detection-logs?scope=all&limit=5"
curl.exe -G "http://127.0.0.1:8000/api/vehicle-registry/advanced-search" --data-urlencode "search_type=plate" --data-urlencode "q=กษ353"
curl.exe "http://127.0.0.1:8000/api/analytics/v2/report?template=overview&source_type=IP_CAMERA"
```

| HTTP | ความหมายและจุดตรวจ |
|---|---|
| `200`, `201`, `202`, `204` | สำเร็จ, สร้างรายการ, รับงานเข้าคิว หรือสำเร็จแบบไม่มี body ตามลำดับ |
| `403` | ตรวจ Host/Origin และการเรียกผ่าน loopback หรือ Frontend proxy |
| `404`, `409`, `413`, `422` | ตรวจรหัสรายการ เงื่อนไขเปลี่ยนสถานะ ขนาดไฟล์ หรือฟิลด์ในคำขอ ตามลำดับ |
| `503` | ใช้ `detail` และ `/api/health` แยกปัญหาที่ PostgreSQL, Central, โมเดล, ภาพ หรือสิทธิ์ของโมดูล |

## Reports & Analytics

เปิด **Management → Reports & Analytics** หรือเข้า [หน้ารายงานบนเครื่องนี้](http://127.0.0.1:5173/reports-analytics.html) เลือกวันที่ แหล่งข้อมูล และตัวกรอง แล้วกด **แสดงรายงาน** ระบบใช้เวลา Asia/Bangkok และรวมผลจาก PostgreSQL schema `lpr` ค่าเริ่มต้นคือ **IP Camera** หากเลือกทุกแหล่ง ระบบแสดงผล **MP4 Testing · TEST DATA** แยกจากกล้อง IP และแยกออกจากสถิติการเข้าพื้นที่และ Watchlist

หน้าเว็บมีแท็บ Traffic, Cameras & Areas, Vehicle Registry, Visitor & Area Access, OCR Performance, Alerts & Watchlist, Storage & Integrity และ Report Generator คลิกช่วงเวลาบนกราฟหรือ **ดูเหตุการณ์** ในตารางเพื่อเปิด Detection Logs พร้อมตัวกรองเดิม ส่งออกรายงานที่แสดงเป็น CSV UTF-8 BOM หรือ XLSX หลายชีตได้จากปุ่มด้านบน สำหรับไฟล์ PDF ให้กด **พิมพ์ / บันทึก PDF** แล้วเลือกบันทึกเป็น PDF ในเบราว์เซอร์

การส่งออกผ่านปุ่มในเว็บบันทึก audit ใน `lpr.audit_logs` เป็นแหล่งที่มา `WEB` โดยเว้น `user_id` หาก API ตอบ `503 analytics_audit_unavailable` ให้ตรวจสิทธิ์เขียนตารางและ sequence ของบัญชี PostgreSQL ที่ Backend ใช้

ประวัติ FPS และกล้องออนไลน์/ออฟไลน์จะปรากฏเมื่อมีข้อมูลสะสม [analytics-metric-history.sql](docker/postgres/analytics-metric-history.sql) เป็น SQL เสนอสำหรับให้ผู้ดูแลตรวจและอนุมัติ ยังไม่ได้รันบนฐานจริงและยังไม่มี collector ส่วนสถานะของ Alerts ขึ้นอยู่กับตารางของโมดูลด้านล่าง

## Vehicle Registry

**Vehicle Lookup** ใช้เส้นทาง `/api/vehicle-registry` เดิม ทั้ง **Vehicle Lookup** และ **Vehicle Registration** เปิดใช้ได้โดยไม่ต้องล็อกอินในโปรเจกต์นี้ ระบบครอบด้านนอกเป็นผู้ควบคุมการเข้าถึงหน้าเว็บและ API

ก่อนเปิดบันทึกทะเบียนผู้มาติดต่อจากเว็บ ให้เจ้าของฐานรัน [visitor-registration-without-actor.sql](docker/postgres/visitor-registration-without-actor.sql) ในฐาน `licenseplate` แล้วรีสตาร์ต Backend โค้ดปัจจุบันไม่ใช้ `TEMPORARY_REGISTRATION_ACTOR_ID` ระบบบันทึกการสร้าง อนุมัติ ปฏิเสธ หรือเพิกถอนรายการ `VISITOR` ที่มาจาก `WEB` ลง `lpr.audit_logs` พร้อมการดำเนินการและเหตุผล โดยเว้น ID ผู้ดำเนินการ

ในหน้า **Vehicle Registration** กด **ลงทะเบียนบุคคลภายนอก** เพื่อเปิดฟอร์ม ระบบอ่านและเขียนรายการประเภท `VISITOR` ใน `lpr.area_vehicle_registrations` คำขอใหม่เริ่มที่ `PENDING` เมื่ออนุมัติ สิทธิ์เริ่มที่เวลาของ PostgreSQL และหมดอายุหลัง 24 ชั่วโมง หน้าเว็บยังแสดงรายการที่หมดอายุและเปิดให้ลงทะเบียนใหม่ได้ พื้นที่แบบ Active ต้องมีอย่างน้อยหนึ่งรายการก่อนส่งคำขอ

เมนู **Maps Management** แสดงหมุดกล้อง IP ที่มีพิกัดบน OpenStreetMap เลือกพื้นที่เดิมหรือกรอกชื่อพื้นที่ใหม่ คลิกแผนที่เพื่อปักหมุด แล้วลากเพื่อปรับตำแหน่ง กด **บันทึกพื้นที่และใช้ลงทะเบียน** เพื่อเปิด Vehicle Registration พร้อมเลือกพื้นที่นั้น ใช้ **แก้ตำแหน่ง** บนหมุดเดิมเพื่อย้ายหมุด

PostgreSQL `lpr.areas` เป็นแหล่งข้อมูลหลักของชื่อและ `area_id` ส่วน `Map/pins.sqlite3` เก็บพิกัดหมุดพร้อม `area_id` สำหรับเชื่อมกับพื้นที่เดิม ตั้ง `MAP_DIR=Map` ใน `.env` ชุดเดียวกับ PostgreSQL ได้ Docker เก็บไฟล์ใน volume `map_data` การปักหมุดให้พื้นที่เดิมใช้สิทธิ์อ่านที่มีอยู่ หากต้องสร้างพื้นที่ใหม่จากแผนที่ ให้เจ้าของฐานข้อมูลเพิ่มสิทธิ์ตาม [visitor-area-map.sql](docker/postgres/visitor-area-map.sql)

### Alerts & Watchlist

หน้า Alerts & Watchlist รองรับตัวกรองระดับและสถานะ ดูหลักฐาน และบันทึกการดำเนินการกับรายการแจ้งเตือน ฐาน `licenseplate` มีตาราง `lpr.watchlists`, `lpr.alert_events` และ `lpr.alert_actions` พร้อมสิทธิ์ของ `lpr_backend` แล้ว การทดสอบอ่าน API ด้วยการตั้งค่าใหม่ได้ `200 OK` และยังไม่มีรายการ ณ เวลาที่ทดสอบ

หลังตั้ง `ALERTS_ENABLED=true` ใน `.env` ให้เริ่ม Backend ใหม่ แล้วเปิด [หน้ารายการแจ้งเตือน](http://127.0.0.1:5173/alerts.html) สำหรับฐานใหม่ ให้ผู้ดูแลรัน [alerts-watchlist.sql](docker/postgres/alerts-watchlist.sql) ก่อนเปิดโมดูล ฐานที่ใช้สคริปต์รุ่นที่บังคับรหัสผู้สร้างและผู้แก้ไข ให้ผู้ดูแลรัน `ALTER TABLE lpr.watchlists ALTER COLUMN created_by DROP NOT NULL, ALTER COLUMN updated_by DROP NOT NULL;` เพื่อรองรับรายการจากเว็บ

ใช้ `.env` ที่รากโปรเจกต์เป็นไฟล์ตั้งค่าของ Backend หากยังไม่มีไฟล์ ให้สร้างตามตัวอย่างด้านล่าง ค่า environment ของกระบวนการ Backend มีลำดับสูงกว่าไฟล์นี้ เริ่ม Backend ใหม่เมื่อเปลี่ยนค่า เปิด `VEHICLE_API_ENABLED` เพื่อค้นทะเบียนผ่าน Central ใช้ `VEHICLE_API_AUTH_TYPE=none` หากเครือข่ายที่รัน Backend เรียก `VP_CHK` ได้โดยไม่ส่ง Credential สำหรับการเปิดไฟล์ ให้ตั้งวิธี Authentication ที่ Central ยืนยันกับ Credential สิทธิ์อ่าน

```dotenv
VEHICLE_API_ENABLED=true
VEHICLE_API_BASE_URL=https://milcoor.rtarf.mi.th/ords/ntsc/CHK
VEHICLE_API_ALLOWED_HOST=milcoor.rtarf.mi.th
VEHICLE_API_AUTH_TYPE=none
VEHICLE_API_VERIFY_SSL=true
```

| Environment | ค่า |
|---|---|
| `VEHICLE_API_BASE_URL`, `VEHICLE_API_ALLOWED_HOST` | HTTPS base URL กับชื่อ host ที่อนุญาต ค่าในตัวอย่างตรงกับ Central Vehicle Registry |
| `VEHICLE_API_KEY`, `VEHICLE_API_AUTH_TYPE`, `VEHICLE_API_AUTH_HEADER` | `none` ใช้เฉพาะค้นทะเบียนผ่าน `VP_CHK` ส่วน `header` หรือ `bearer` ใช้ Credential ฝั่ง Backend ตามที่ผู้ดูแลยืนยัน ค่า `UNCONFIRMED` ปิดการเรียก API |
| `VEHICLE_API_TIMEOUT`, `VEHICLE_API_MAX_FILE_BYTES`, `VEHICLE_API_MAX_CONCURRENT` | ค่าเริ่มต้น 15 วินาที, 10 MiB ต่อไฟล์ และ 4 งานพร้อมกัน |
| `VEHICLE_API_VERIFY_SSL` | ต้องตั้งเป็น `true` เพื่อให้ Backend ตรวจ TLS Certificate |
| `VEHICLE_REGISTRY_FIELD_MAP` | ตั้งเพิ่มเมื่อผู้เรียก API เดิมต้องใช้ชื่อฟิลด์เฉพาะ ตัวแปลงฟิลด์เดิมไม่ให้สิทธิ์เปิดไฟล์ |

หน้าเว็บใช้ `GET /api/vehicle-registry/search?plate=...&offset=...` และ `GET /api/vehicle-registry/{rg_id}/{kind}` โดย `kind` เป็น `image`, `license` หรือ `tax` สิทธิ์เปิดไฟล์อ้างอิงสถานะไฟล์จากผลค้นหาของ Backend และหมดอายุใน 5 นาที ค้นหาใหม่เมื่อสิทธิ์หมดอายุ ส่วนเส้นทาง POST เดิมสำหรับค้นหาและรายละเอียดรองรับผู้เรียกเดิม

Backend ติดต่อ Central ด้วย GET ผ่าน HTTPS และสร้าง URL เองตาม endpoint ตรวจสถานะไฟล์ ขนาด MIME และลายเซ็นไฟล์ก่อนส่งให้หน้าเว็บ ภาพรถเปิดเป็นภาพในหน้า ส่วนเอกสารทะเบียนและภาษีดาวน์โหลดเป็นไฟล์ PDF หรือภาพตามชนิดที่ได้รับ บันทึก Audit Log เฉพาะประเภทงาน ผล HTTP และเวลาที่ใช้ หากวางหลัง HTTPS reverse proxy ให้หลีกเลี่ยงการบันทึก query ทะเบียนหรือรหัสเอกสารใน access log ของ proxy

ช่องค้นหาจะส่ง `6 กล 453` เป็น `RG_LNUMBER=6กล453` ไปยัง `VP_CHK` การค้นหาอัตโนมัติส่งทุกเหตุการณ์ที่มี `plate_number` รวมถึงเหตุการณ์ที่ OCR ยังรอตรวจสอบ จังหวัดที่ OCR อ่านได้ใช้ตรวจผลและแสดงในหน้าเว็บ ระบบยืนยันผลค้นหาเมื่อมีทะเบียนตรงกันเพียงรายการเดียว และเก็บรหัสจังหวัดตามที่ Central ส่งมา

ในตาราง **ทะเบียนล่าสุด** ของหน้า MP4 และกล้อง IP คอลัมน์ **ชื่อ-สกุล / หน่วยงาน** แสดง `biog_name` บรรทัดแรกและ `biog_unitname` บรรทัดถัดไป ส่วน Detection Logs แสดงรายละเอียดของเหตุการณ์ที่เลือก แต่ละแถวอัปเดตแยกตาม Event ID และ Source ID

| สถานะ API | สิ่งที่แสดงในหน้าเว็บ |
|---|---|
| `PENDING` | กำลังตรวจสอบ |
| `MATCHED` | พบทะเบียน พร้อมชื่อผู้ลงทะเบียนและหน่วยงานที่มี |
| `NOT_REGISTERED` | ไม่พบทะเบียน |
| `API_ERROR` | เชื่อมต่อฐานข้อมูลไม่ได้ |
| `REVIEW` | รอตรวจสอบข้อมูล |
| `NOT_CHECKED` | ยังไม่ได้ตรวจสอบ |

Worker พักข้อมูลเหตุการณ์ใน `vehicle_event_registry` พร้อมเก็บภาพหลักฐานก่อนส่งคำขอไปยัง Central ทั้งกล้อง IP และ MP4 ส่งทุกเหตุการณ์ที่มี `plate_number` ไปค้น โดยค้นแยกตาม Event ID งานที่ค้างจะกลับมาทำต่อหลังรีสตาร์ต ระบบลองใหม่หนึ่งครั้งสำหรับข้อผิดพลาดชั่วคราว และบันทึกเหตุการณ์พร้อมหลักฐานเป็น `API_ERROR` เมื่อการค้นสิ้นสุดด้วยข้อผิดพลาด

ผลค้นทะเบียนและผลตรวจ OCR เป็นคนละสถานะ ผลตรงเพียงรายการเดียวบันทึกชื่อ หน่วยงาน และข้อมูลรถได้แม้ OCR ยังเป็น `REVIEW` หรือจังหวัดที่อ่านได้ต่างจาก Central หาก OCR กำลังรอผลหลายเฟรม Backend พักผลค้นไว้ก่อน แล้วบันทึกผลด้วย Event ID เดิมเมื่อการยืนยันสิ้นสุด กรณี OCR ตรวจพบว่าเลขทะเบียนเปลี่ยนระหว่างติดตาม หรือ Central พบทะเบียนตรงกันหลายรายการ ระบบเว้นชื่อเจ้าของและตั้งผลค้นเป็น `REVIEW`

ประเภทรถใช้ผลจาก Central เมื่อรายการที่ตรงกันส่งประเภทที่ระบุได้ชัดเจน หากไม่มีประเภทจาก Central ระบบใช้ YOLO หรือแพตเทิร์น OCR ตามหลักฐานที่มี และแสดง **ไม่ทราบประเภท** เมื่อแยกไม่ได้ Backend คงผล Classifier และ OCR เดิมในรายละเอียด การตอบกลับ Central ที่ตรวจพบในการทดสอบมีชื่อ หน่วยงาน และข้อมูลรถ ส่วนฟิลด์ประเภทไม่อยู่ในรายการตัวอย่าง หาก Central เพิ่มฟิลด์ชื่อเฉพาะ ให้กำหนดชื่อฟิลด์จริงผ่านคีย์ `vehicle_type` ใน `VEHICLE_REGISTRY_FIELD_MAP` ระบบรับเฉพาะชื่อประเภทที่รู้จักและไม่อนุมานจากชื่อรุ่น การตรวจสิทธิ์เข้าพื้นที่และ Watchlist ยังอ้างอิงหลักฐาน OCR ที่ผ่านเงื่อนไขเดิม

เมื่อได้ผลค้นหา ระบบบันทึก `registry` ใน `ocr.json` และ SQLite ภายใต้ Event ID เดียวกัน สถานะในตาราง `vehicle_event_registry` และข้อมูลเหตุการณ์ใน SQLite ใช้ธุรกรรมเดียวกัน จากนั้นระบบอัปเดต [CSV หลักและรายวัน](#csv-และการย้ายข้อมูลเดิม)

บน Windows ให้ใช้ `setup-security.ps1` เพื่อกำหนด DACL ของ `.env`, `RESULTS_DIR`, `uploads` และ `CAMERA_CONFIGS_DIR` สำหรับบัญชีที่รัน Backend, SYSTEM และ Administrators สคริปต์ตรวจไฟล์เดิมรวมถึงฐานข้อมูลและหลักฐานก่อนเปลี่ยน inheritance ของโฟลเดอร์หลัก ส่วน Backend ตรวจสิทธิ์ตอนเริ่มโดยอ่าน ACL เท่านั้น ใช้สิทธิ์แบบเดียวกันกับชุดสำรองที่มีข้อมูลผู้ลงทะเบียนหรือ API key

หน้าเว็บอ่านผลที่บันทึกแล้วจาก `GET /api/vehicle-registry/events?event_id=<id>` และส่ง `event_id` ซ้ำใน query เดียวกันเพื่อขอผลหลายเหตุการณ์ได้ ใช้ `POST /api/vehicle-registry/events/{event_id}/retry` เพื่อค้นใหม่สำหรับเหตุการณ์ `API_ERROR` หรือ `NOT_REGISTERED` ที่มีเลขทะเบียน เมื่อค้นเสร็จ ระบบอัปเดต JSON, SQLite, PostgreSQL และไฟล์ CSV ด้วย Event ID เดิม

การค้นด้วยตนเองและ Worker ใช้ Client และการอ่านผลแบบเดียวกัน ตัว Worker ตรวจทะเบียนให้ตรงหลังปรับรูปแบบตัวเลขไทย ช่องว่าง และอักขระจัดรูปแบบที่มองไม่เห็น เกณฑ์ Thai Plate Validator สำหรับ OCR คงเดิม ผลตอบกลับที่ตรวจยืนยันโครงสร้างหรือการแบ่งหน้าไม่ได้จะเป็น `API_ERROR` บันทึกการทำงานเชื่อมขั้นตอนด้วย Event ID และรายงานจำนวนรายการกับสถานะ โดยเว้นค่าทะเบียนและข้อมูลผู้ลงทะเบียน

## ค้นประวัติและดูหลักฐาน

เปิด **Detection Logs** จาก Sidebar พิมพ์ทะเบียน จังหวัด หรือชื่อแหล่งภาพ แล้วเลือกแหล่งภาพ ประเภทรถ สถานะ และช่วงวันที่ตามต้องการ กด **ค้นหา** เพื่ออัปเดตตารางและตัวเลขสรุป ระบบเรียงรายการใหม่ก่อนและแยกข้อมูลทะเบียนกลางออกจากข้อมูลผู้มาติดต่อในตาราง

คลิกทะเบียนเพื่อเปิดภาพเต็ม ภาพป้าย ข้อความ OCR ต้นฉบับ และข้อมูลที่บันทึกของเหตุการณ์เดียวกัน คลิกภาพเพื่อขยาย เวลารับเฟรมใช้ Asia/Bangkok และเวลาตำแหน่งในไฟล์ MP4 แสดงแยก เมื่อรายการไม่มีสถานะประเมิน ระบบจะแสดง **Not Evaluated** กรณีมี VALID, INVALID หรือ REVIEW ระบบจะแสดงตามค่าใน event

Detection Logs เปิดที่ **ทั้งหมด** เพื่อแสดงทั้งสองกลุ่ม ตัวกรอง **ผ่านเกณฑ์** แสดงเหตุการณ์ที่ผ่านกฎ OCR หรือพบทะเบียนตรงเพียงรายการเดียวใน Central พร้อมชื่อผู้ลงทะเบียน กรณีที่ผ่านจาก Central จะแสดง **ยืนยันจากทะเบียนกลาง** และเก็บผล OCR เดิมในรายละเอียด เหตุการณ์ที่ยังไม่ผ่านทั้งสองเงื่อนไขอยู่ใน **รอตรวจสอบ**

Hurricane OCR ส่งข้อความโดยไม่มีคะแนนรายป้าย ผลจะแสดงคะแนน `UNAVAILABLE` และใช้ทะเบียนกับจังหวัดที่ตรงกันจากสองเฟรมที่ตรวจผ่านติดต่อกันใน Tracking ID เดียวกัน ค่า `OCR_DISPLAY_THRESHOLD` ใช้เมื่อมีคะแนน OCR จากแหล่งที่เชื่อถือได้

ผลยืนยันบันทึกได้หนึ่งครั้งต่อ Tracking ID และกันซ้ำข้าม track ในแหล่งภาพเดียวกันด้วยทะเบียน จังหวัด และ `PLATE_COOLDOWN` ประวัติแสดงเหตุการณ์ที่มีผลอ่านหรือเหตุผลตรวจต่างกัน ระบบเก็บข้อความ OCR ดิบและผลที่ปรับรูปแล้วจากแต่ละครั้ง รวมถึงครั้งที่ตัดเหตุการณ์ซ้ำ ใน `results/YYYY-MM-DD/ocr_attempts.jsonl` และใช้ `ocr_attempt_id` ใน `ocr.json` เพื่ออ้างกลับไปยังผลครั้งที่บันทึกเป็นเหตุการณ์

ในโหมด `DB_ENGINE=postgresql` Detection Logs อ่านจาก `lpr.plate_events`, `lpr.vehicle_event_registry` และ `lpr.event_images` ส่วนข้อมูลผู้มาติดต่อมาจาก `lpr.area_access_logs` และ `lpr.area_vehicle_registrations` เมื่อ Backend มีสิทธิ์อ่าน หน้าเว็บขอภาพผ่าน Backend ซึ่งใช้ `storage_file_id` ดาวน์โหลดจาก Storage และโหลดภาพใหม่เมื่อสถานะเปลี่ยนเป็น `COMPLETED`

Live Monitoring และ MP4 Testing แสดงสถานะ `PENDING` ระหว่างรอผลและอัปเดตอัตโนมัติเมื่อผลค้นพร้อม ส่วน Detection Logs แสดงเฉพาะเหตุการณ์ที่บันทึกเสร็จแล้ว พร้อมข้อมูลทะเบียนกลางจากผลที่บันทึกกับ Event ID เดิม

ในโหมด SQLite หน้า Detection Logs อ่าน `results/index.sqlite3` และใช้ CSV ที่ตรวจสอบ Event ID ได้เป็นประวัติสำรอง รายการเหล่านี้มีป้าย **CSV สำรอง** และมีเฉพาะในโหมด SQLite

กด **ตรวจความสอดคล้องของข้อมูลและภาพหลักฐาน → ตรวจสอบข้อมูล** เพื่ออ่านรายงานเปรียบเทียบ SQLite กับ CSV รวมถึงตรวจคิว ข้อมูลอ้างอิง PostgreSQL และภาพในเครื่อง

ใช้ **ตรวจหลักฐานที่ไม่มีรายการใน SQLite** เมื่อต้องการดูรายงานไฟล์ตกหล่น ระบบไม่เพิ่มรายการ CSV เข้า SQLite และไม่เรียก YOLO/OCR เพื่อตรวจเหตุการณ์เก่า

หน้าเว็บตรวจเลขลำดับล่าสุดทุกวินาทีและเพิ่มรายการใหม่อัตโนมัติบนหน้าแรก ภาพหลักฐานที่เลือกยังเปิดอยู่ตามเดิม หน้าถัดไปคงชุดรายการเดิมไว้และมีปุ่ม **ดูเหตุการณ์ใหม่** ผลค้นทะเบียนอัปเดตในแถวเดิมทุกหน้าโดยอ้าง Event ID และ Source ID SQLite ใช้ WAL เพื่อให้การอ่านประวัติพร้อมกับการบันทึกเหตุการณ์ได้

ปุ่ม **ดาวน์โหลด CSV** และ **ดาวน์โหลด XLSX** ส่งออกทุกหน้าที่ตรงกับตัวกรองที่กดค้นหาล่าสุด การส่งออกจาก Live Monitoring และ MP4 Testing ใช้ API และพฤติกรรมเดิม

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/detection-logs` | ค้นด้วย `q`, `source_id`, `vehicle_type`, `status`, `date_from`, `date_to` และ `scope=passed\|review\|all` พร้อม `limit`/`offset` คืนรายการและจำนวนตามสถานะ |
| GET | `/api/detection-logs/filters` | รายชื่อแหล่งภาพและประเภทรถที่มีในประวัติ |
| GET | `/api/detection-logs/{event_id}` | รายละเอียดเหตุการณ์ |
| GET | `/api/detection-logs/revision` | เลขลำดับล่าสุดสำหรับตรวจว่ามีเหตุการณ์ใหม่หรือไม่ |
| GET | `/api/detection-logs/integrity` | เปรียบเทียบ SQLite กับ CSV เพิ่ม `include_evidence=true` เพื่อตรวจคิว ข้อมูลอ้างอิง PostgreSQL และภาพในเครื่อง |
| GET | `/api/detection-logs/orphans` | ตรวจโฟลเดอร์หลักฐานที่ไม่มี Event ID ใน SQLite ตามคำขอ |
| GET | `/api/detection-logs/{event_id}/evidence/{kind}` | เปิด `full` หรือ `crop` ที่บันทึกไว้สำหรับ event นั้น คืน `404` เมื่อภาพไม่อยู่ |
| GET | `/api/detection-logs/export/{format}` | ส่งออก `csv` หรือ `xlsx` ตามตัวกรองเดียวกับตาราง |

## ดูกล้อง IP หลายตัว

เมนู **Tracking Overlay** จำค่าที่เลือกในเบราว์เซอร์และเปลี่ยนได้โดยไม่ต้องเปิดกล้องใหม่

- **Smooth Tracking** เป็นค่าเริ่มต้น ใช้ YOLO ระบุตำแหน่งและ Track ID แล้วใช้ OpenCV จับคู่ภาพป้ายในบริเวณใกล้ตำแหน่งล่าสุดระหว่างเฟรม แสดง Track ID และเปอร์เซ็นต์จาก YOLO ครั้งล่าสุด กรอบคาดการณ์มีอายุไม่เกิน 750 มิลลิวินาที และหายเมื่อจับคู่ไม่ได้
- **Detection Only** วาดกรอบเมื่อหมายเลขเฟรมตรงกับผล YOLO กด **กรอบ** เพื่อดูเฟรมตรวจจับล่าสุดและค่าความมั่นใจจากเฟรมนั้น
- **Off** ซ่อนกรอบและข้ามการประมวลผล Visual Tracking สำหรับคำขอนั้น

คำขอ Preview ที่เพิ่ม `overlay=smooth|detection|off` รับ JPEG ดิบและ JSON ใน header `X-Preview-Overlay` โดยใช้พิกัดกรอบแบบ normalized ระหว่าง 0–1 และมี Source ID, หมายเลขเฟรม, เวลา, session และสถานะกำกับ หน้าเว็บตรวจ metadata ก่อนวาด Canvas แยก JPEG และกล้องใช้เส้นทางเดิมเมื่อเรียก endpoint โดยไม่ส่ง `overlay`

ใน **Live Monitoring** เลือกจำนวนช่องได้ตั้งแต่ 1–10 ช่อง กริดปรับจำนวนคอลัมน์และขนาดช่องตามพื้นที่แสดงผล เมื่อเปิดหน้า ระบบเรียกกล้องที่บันทึกไว้ตามช่องที่จำได้และเติมช่องว่างให้อัตโนมัติ ใช้เมนูใต้ภาพเพื่อเปลี่ยนกล้องหรือสลับตำแหน่งกล้องระหว่างช่องได้

- กด **เต็มจอ** ในช่องที่ต้องการ และกด **ออกเต็มจอ** หรือ `Esc` เพื่อกลับสู่ Grid
- กด **รายละเอียด** เพื่อดู Source ID และควบคุมการหยุดหรือลบแหล่งภาพ จากหน้า **กล้อง IP ที่บันทึกไว้** กด **เชื่อมต่อ** เพื่อเปิดกล้องเดิมอีกครั้ง
- จำนวนช่องเป็นการตั้งค่าการแสดงผล ส่วนเพดาน 16 แหล่งภาพที่ทำงานพร้อมกันใช้ร่วมกันระหว่างกล้อง IP และ MP4 ใน backend

**Auto** ลดขนาดและอัตราขอภาพเมื่อเปิดหลายช่อง สามารถเลือกคุณภาพ Low, Medium หรือ High และกำหนดอัตราเป้าหมายได้เอง ตัวเลข FPS บนช่องวัดจากภาพที่เบราว์เซอร์ถอดรหัสและวาดได้จริง Preview ใช้เฟรมล่าสุดและข้ามเฟรมระหว่างทางได้ เมื่อพบป้าย กรอบจะแสดงเปอร์เซ็นต์ความมั่นใจที่มุมขวาบน กด **กรอบ** เพื่อสลับไปดูเฟรมตรวจจับล่าสุด และกดภาพหลักฐานย่อเพื่อดูภาพจากเหตุการณ์ OCR ล่าสุด

| โปรไฟล์ภาพ | ขอบด้านยาวสูงสุด | JPEG quality |
|---|---:|---:|
| Low | 480 px | 54 |
| Medium | 800 px | 68 |
| High | 1,280 px | 78 |

Auto ตั้งเป้า 24 FPS สำหรับช่องเดียวหรือเต็มจอ, 15 FPS สำหรับ 2–4 ช่อง และ 8 FPS สำหรับ 5–10 ช่อง อัตราจริงขึ้นกับกล้องและเครื่องที่ใช้ ใน **การรับภาพ** ตั้งจำนวนคำขอพร้อมกันและ timeout ได้ ส่วน backend จำกัด encode พร้อมกัน 4 งาน การปรับคุณภาพ Preview มีผลเฉพาะภาพที่แสดงบนเว็บ

## จัดการกล้องและแผนที่

เปิดหน้า **Camera Management & Map** จาก Sidebar ซ้าย เลือก **Live Monitoring** เมื่อต้องการกลับไปดูภาพสด หรือ **MP4 Testing** เพื่อทดสอบวิดีโอ บนแท็บเล็ตและมือถือให้กดปุ่มเมนูด้านบนเพื่อเปิด Sidebar

- เพิ่มหรือแก้ไขข้อมูลกล้อง ค้นหาด้วยชื่อ รหัส หรือตำแหน่ง และกรองตามสถานะหรือกล้องที่ยังไม่มีหมุด
- กรอกละติจูดและลองจิจูดเป็นคู่ หรือเลือกตำแหน่งบนแผนที่แล้วลากหมุดเพื่อปรับ พิกัดเป็น WGS84 ส่วนภาพพื้นหลังใช้ Web Mercator จึงแสดงตำแหน่งขั้วโลกที่ขอบแผนที่
- ใช้ **ค้นหาสถานที่บนแผนที่** แล้วเลือกผลค้นหาเพื่อซูมไปยังบริเวณนั้น จากนั้นคลิกวางหมุดขณะเพิ่มหรือแก้ไขกล้อง การค้นหาส่งเฉพาะข้อความที่กดค้นหาไปยัง Photon และต้องใช้อินเทอร์เน็ต สำหรับ Photon instance ของตนเอง ให้กำหนด `<meta name="place-search-url" content="…">` ใน `cameras.html` โดยใช้ URL ของ API ค้นหา [Photon](https://github.com/komoot/photon#demo-server)
- กด **เพิ่มกล้อง IP** แล้วกรอก URL (เช่น `rtsp://10.100.236.203:554`), ชื่อผู้ใช้, รหัสผ่าน, ชื่อกล้อง และชื่อตำแหน่งที่ตั้ง จากนั้นปักหมุดหรือกรอกพิกัดทั้งสองช่อง กด **บันทึก** เพื่อเปิดแหล่งภาพและกลับหน้ากล้อง IP เพื่อดูภาพ
- หากเริ่ม backend ใหม่ หยุดสตรีม หรือลบแหล่งภาพที่กำลังทำงาน กล้องที่บันทึกไว้ยังแสดงในหน้า **กล้อง IP** ให้กด **เชื่อมต่อ** เพื่อเปิดภาพใหม่โดยใช้ค่าที่บันทึกไว้ ส่วนรายการทะเบียนเดิมที่ยังไม่มีไฟล์ตั้งค่าจะใช้การผูกแหล่งภาพด้วยตนเอง
- การนำกล้องออกจากทะเบียนต้องยืนยันและจะเก็บรายการไว้ในฐานข้อมูลในสถานะเก็บถาวร สตรีมและเหตุการณ์เดิมยังเข้าถึงผ่านหน้าสตรีมมิ่งและ API เดิม

ข้อมูลทะเบียนอยู่ใน `cameras.sqlite3` ในไดเรกทอรี `RESULTS_DIR` เดียวกับผลตรวจ ระบบสร้างตารางและดัชนีให้ในการเรียก API ทะเบียนครั้งแรก สำรองไฟล์นี้ขณะปิด backend เพื่อเก็บข้อมูลกล้อง หากย้อนกลับโค้ด ให้เก็บไฟล์นี้ไว้สำหรับเปิดใช้ฟีเจอร์อีกครั้ง ฐานข้อมูลเหตุการณ์ `index.sqlite3` ใช้สคีมาเดิม

กล้องใหม่มีไฟล์ `camera-configs/<camera-id>.json` ค่า URL เต็มและข้อมูลเข้าสู่ระบบเข้ารหัสด้วย DPAPI บน Windows โดยค่าเริ่มต้น หรือ AES-256-GCM เมื่อกำหนด `CAMERA_CREDENTIAL_KEY_FILE` ไฟล์แสดงชื่อกล้อง ชื่อสถานที่ พิกัด และปลายทางแบบย่อ สำรองโฟลเดอร์นี้พร้อม `cameras.sqlite3` และสำรองคีย์ Linux แยกไว้ สามารถกำหนดโฟลเดอร์อื่นผ่าน `CAMERA_CONFIGS_DIR` ก่อนเริ่ม Backend

| Method | Path | ใช้งาน |
|---|---|---|
| GET | `/api/camera-registry?q=...&limit=100&offset=0` | ค้นหาและแบ่งรายการเป็นหน้า ส่ง `items` และ `total` |
| POST | `/api/camera-registry` | เพิ่มข้อมูลกล้อง รับชื่อและฟิลด์เสริมสำหรับตำแหน่ง รายละเอียด หมายเหตุ และรหัสแหล่งภาพ |
| POST | `/api/camera-registry/setup` | บันทึกกล้อง IP พร้อมการตั้งค่าการเชื่อมต่อและพิกัด แล้วลองเปิดแหล่งภาพ |
| GET | `/api/camera-registry/configured` | รายการกล้องที่มีไฟล์ตั้งค่าสำหรับหน้ากล้อง IP |
| POST | `/api/camera-registry/{camera_id}/start` | เปิดแหล่งภาพจากไฟล์ตั้งค่าที่บันทึกไว้ |
| GET | `/api/camera-registry/{camera_id}` | อ่านรายละเอียดและสถานะแหล่งภาพปัจจุบัน |
| PATCH | `/api/camera-registry/{camera_id}` | แก้เฉพาะฟิลด์ที่ส่ง กล้องพร้อมการตั้งค่าเชื่อมต่อต้องมีสถานที่และหมุด ส่วนทะเบียนเดิมล้างหมุดด้วย `null` ทั้งสองพิกัดได้ |
| DELETE | `/api/camera-registry/{camera_id}` | เก็บข้อมูลกล้องถาวรและตอบ `204` |

หน้าแผนที่ใช้ Leaflet 1.9.4 และโหลดภาพพื้นหลังจาก OpenStreetMap ตามพื้นที่ที่เปิดดู การแก้ไขและกรอกพิกัดยังใช้ได้เมื่อโหลดภาพพื้นหลังไม่ได้ ส่วนการค้นหาสถานที่ต้องติดต่อ Photon หากใช้ tile provider อื่น ให้กำหนด `<meta name="tile-url" content="…">` ใน `cameras.html` และปรับเครดิตให้ตรงกับผู้ให้บริการ [นโยบายการใช้ tile ของ OpenStreetMap](https://operations.osmfoundation.org/policies/tiles/)

API รายการกล้องส่งเฉพาะข้อมูลกำกับและรหัสแหล่งภาพ บริการเริ่มต้นฟังบน localhost หากเปิดให้เข้าถึงจากเครื่องอื่น ต้องจัดการการยืนยันตัวตนและสิทธิ์เข้าถึงก่อน

## ไฟล์ในเครื่องและ Git

`.gitignore` กันค่าตั้งใน `.env` และไฟล์ TLS ออกจาก Git พร้อมข้อมูลที่ระบบสร้างใน `results/`, `uploads/`, `camera-configs/` และ `Map/` รวมถึงฐานข้อมูลและไฟล์สำรองภายในเครื่อง น้ำหนักโมเดลที่ Git ติดตามอยู่แล้วใช้ตามเดิม ส่วนไฟล์น้ำหนักที่ดาวน์โหลดหรือสร้างเพิ่มจะถูก ignore

ชุดวิดีโอใน `development/videos/`, ชุด deploy ใน `dist/` และข้อมูลสำหรับย้ายที่พักไว้ใน `migration-data/` เก็บไว้ในเครื่อง หากตั้งค่าเครื่องใหม่ ให้ใช้ `.env.example` เป็นแบบฟอร์มสำหรับกรอกค่าเฉพาะเครื่อง

ถ้าเปลี่ยน `RESULTS_DIR`, `CAMERA_CONFIGS_DIR` หรือ `MAP_DIR` ไปเป็นชื่อโฟลเดอร์อื่นภายในโปรเจกต์ ให้ตรวจพาธนั้นด้วย `git check-ignore -- <path>` ก่อน stage ไฟล์

## การตั้งค่าและความปลอดภัย

- ใช้ `.env.example` เป็นแม่แบบและเก็บค่าจริงไว้ใน `.env` บนเครื่อง ค่าที่ตรงกับค่าเริ่มต้น เช่น schema `lpr`, TLS `verify-full`, ขนาด pool, ค่า retry ของ Storage และตำแหน่ง `Map/` จะถูกใช้จากโค้ดโดยอัตโนมัติ สำหรับการรันตรงให้กำหนด `DB_SSLROOTCERT` และกำหนด `LOG_IMAGE_UPLOADS_CA_FILE` เมื่อใช้ CA ภายใน สำหรับ Docker ให้ใช้พาธไฟล์ฝั่งโฮสต์ใน production overlay
- API อัปโหลด MP4 รับไฟล์เดียวและจำกัดขนาดคำขอก่อนแยก multipart แม้ผู้ส่งไม่ได้ระบุ `Content-Length` จากนั้นตรวจหัวไฟล์ MP4 และบังคับขนาดไฟล์อีกครั้ง
- การเปิดกล้องปฏิเสธ URL ผิดรูปแบบและปลายทางที่ระบุเป็น loopback, link-local, multicast หรือ unspecified สามารถตั้ง `CAMERA_ALLOWED_HOSTS` เป็นรายการ IP หรือชื่อ DNS ของกล้องคั่นด้วยจุลภาค สำหรับเครื่องที่ต่อเครือข่ายหลายวง ให้จำกัดการเชื่อมต่อจาก Backend ไปยังปลายทางที่ต้องใช้ด้วยกฎเครือข่ายของเซิร์ฟเวอร์
- Frontend ตรวจ Host และตัด proxy headers ก่อนส่งต่อ API เบราว์เซอร์ถูกจำกัดให้โหลดสคริปต์และฝังหน้าได้เฉพาะ origin เดียวกัน และส่ง Referer เฉพาะภายใน origin เดียวกัน การใช้งานภายนอกผ่าน SSH tunnel หรือ reverse proxy ต้องรักษาขอบเขตการเข้าถึงของแอป
- สแกน Python dependencies ด้วย `pip-audit` และอัปเกรด Pillow, cryptography และ Transformers แล้ว OCR โหลด base model ในเครื่องจาก safetensors และไม่อนุญาตให้รันโค้ดระยะไกล ส่วน Detector และ Classifier ใช้ checkpoint ที่เชื่อถือได้จากชุด deploy
- บน Windows ที่ใช้ PyTorch CUDA `2.11.0+cu128` ยังต้องใช้ `setuptools<82` ผลสแกนหลังอัปเดตยังพบ 2 รายการไม่ซ้ำใน `setuptools 81.0.0` คือ `PYSEC-2026-3447` และ `GHSA-xmj3-9gf7-h52w` อิมเมจ CPU กำหนดขั้นต่ำ `84.1` ส่วน Compose CUDA ใช้ขอบเขตที่เข้ากับ PyTorch เดิม

## ทดสอบ

บน Windows เปิด `start-backend.ps1` และ `start-frontend.ps1` คนละหน้าต่างเหมือนเดิม แล้วเข้า `http://127.0.0.1:5173/` วิดีโอทดสอบอยู่ใน `development/videos/` หากอัปเดตจากรุ่นก่อนแล้วพบว่า Python ยังไม่มี `cryptography` ให้ติดตั้งตาม `requirements.txt` ก่อนเริ่ม Backend ใหม่ การทดสอบจากเว็บใช้ PostgreSQL และ File Storage ตามค่าที่กำหนดใน `.env`

```powershell
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
uv pip check --python .venv/Scripts/python.exe
.venv/Scripts/python.exe -m pytest development/tests/backend -q --basetemp=.pytest_tmp
node --test development/tests/frontend/*.test.mjs
.venv/Scripts/python.exe -m backend.postgres_migration --dry-run --include-manifest
.venv/Scripts/python.exe -m backend.integrity
```

ผล regression วันที่ 1 ธันวาคม 2569 ผ่าน Backend **181 เทสต์** และ Frontend **5 เทสต์** ทดสอบหน้า Live Monitoring ใน Chrome ด้วยข้อมูลกล้องจำลอง ครอบคลุม 1–10 ช่อง การปรับตามขนาดหน้าจอ การเชื่อมต่อเมื่อเปิดหน้า และการเลือกกล้องใต้สตรีม การตรวจไฟล์ระยะไกลเป็นแบบเลือกเปิดด้วย `python -m backend.integrity --remote-limit 2` และดาวน์โหลดเฉพาะภาพที่บันทึกว่าอัปโหลดสำเร็จแล้วเพื่อตรวจขนาดและ SHA-256

ผล regression หลังปรับการเข้าใช้รายงานวันที่ 2 ธันวาคม 2569 ผ่าน Backend **192 เทสต์** และ Frontend **5 เทสต์** ทดสอบเปิดรายงานและรายการเหตุการณ์โดยไม่ล็อกอินกับ PostgreSQL จริงแบบอ่านอย่างเดียว ส่วนการส่งออก CSV, XLSX และพิมพ์ใช้การจำลองการเขียน audit ในชุดทดสอบ

ชุด Docker ผ่าน Backend **193 เทสต์** และ Frontend **6 เทสต์** ทดสอบเริ่มอิมเมจทั้งสอง ติดต่อ API ผ่าน Unix socket และโหลด Detector กับ Classifier ในอิมเมจ Backend แล้ว การตรวจ PostgreSQL ผ่าน TLS และการอ่านสถานะแอปใน File Storage API จาก Docker ผ่าน ส่วนการทดสอบกล้องและ OCR ครบวงจรบนเซิร์ฟเวอร์ปลายทางยังรอดำเนินการ

ชุดทดสอบเฉพาะ Vehicle Registration และ Area Access หลังปรับการบันทึกจากเว็บผ่าน **13 เทสต์** และ Frontend ผ่าน **5 เทสต์** การสร้างรายการในชุดทดสอบใช้ฐานข้อมูลจำลอง

ผล regression หลังปรับเงื่อนไขค้นทะเบียนและประเภทรถผ่าน Backend **198 เทสต์** และ Frontend **6 เทสต์** ครอบคลุมการส่งเหตุการณ์ที่มีทะเบียนเข้าคิว การคงผล OCR แยกจากผล Central การใช้ประเภทจาก Central เมื่อมีข้อมูล และการใช้ผลในเครื่องเมื่อ Central ไม่มีประเภท เคสประเภทจาก Central ใช้ข้อมูลจำลอง เนื่องจากการตอบกลับจริงที่สุ่มตรวจยังไม่มีฟิลด์ประเภท

ผลตรวจรอบอัปเดตคู่มือผ่าน Backend **203 เทสต์** และ Frontend **6 เทสต์** ตรวจ dependency ด้วย `uv pip check` และเทียบ method กับ path ใน README ตรงกับ FastAPI OpenAPI ครบ **59 รายการ**

ชุดทดสอบครอบคลุมการเลือก crop การจับคู่หลักฐาน การทิ้งงานค้างก่อน Seek การบันทึกข้ามการเริ่ม Backend ใหม่ การแยกทะเบียนสองและสามบรรทัด จังหวัดกำกวม เกณฑ์ Classifier การจัดคิวค้นทะเบียนกลาง รวมถึง CSV/XLSX และ Preview API การทดสอบ Registry ใช้ Mock Response การวัดความแม่นยำของโมเดลต้องใช้ภาพจริงที่มีคำตอบอ้างอิง

## แก้ปัญหาเบื้องต้น

| อาการ | สิ่งที่ตรวจ |
|---|---|
| หน้าเว็บติดต่อ API ไม่ได้ | เปิด backend และตรวจ [API health](http://127.0.0.1:8000/api/health) ตรวจพอร์ตและ `plate_api_url` หากเคยเปลี่ยน |
| Reports & Analytics ยังตอบ `403 analytics_access_required` | กด `Ctrl+C` ในหน้าต่าง Backend เดิม รัน `.\start-backend.ps1` จากรากโปรเจกต์ แล้วรีเฟรชหน้าเว็บ |
| Alerts & Watchlist ตอบ `503 alerts_unavailable` | ตรวจตารางจาก [alerts-watchlist.sql](docker/postgres/alerts-watchlist.sql) และค่า `ALERTS_ENABLED=true` ก่อนเริ่ม Backend ใหม่ |
| Preview, บันทึกกล้อง หรือ XLSX ตอบ 404 | ตรวจว่ามี route ใน [API docs](http://127.0.0.1:8000/docs) หาก backend ยังใช้โค้ดเก่า ให้หยุดบริการเมื่อสะดวกแล้วเปิดใหม่ |
| บันทึกกล้องได้แต่ภาพไม่มา | ตรวจ scheme, IP, port และ path ของสตรีม รวมถึงสิทธิ์ของบัญชีกล้องและเครือข่าย กรอกชื่อผู้ใช้กับรหัสผ่านแยกจาก URL |
| เปิดกล้องที่บันทึกไว้ไม่ได้หลังย้ายเครื่อง | ตรวจว่าบัญชี Windows เปิดข้อมูล DPAPI ได้ หากเปิดไม่ได้ ให้บันทึกค่าการเชื่อมต่อใหม่บนเครื่องปลายทาง |
| มีภาพแต่ยังไม่มีทะเบียน | ตรวจ `stages.vision`, `stages.ocr`, `frames` และ `ocr_queue` ตามหัวข้อ **ตรวจว่าโมเดลทำงานหรือไม่** แล้วลองภาพที่เห็นป้ายชัด |
| มีผลใน **ทั้งหมด** แต่ไม่ขึ้นใน **ผ่านเกณฑ์** | เปิดรายละเอียดแล้วตรวจ `validation_reason` และ `ocr_display_reason` เช่น `INCOMPLETE_PLATE`, `NO_CLASSIFICATION`, `VEHICLE_TYPE_CONFLICT` หรือ `OCR_CONSENSUS_PENDING` |
| ค้นทะเบียนกลางได้ `503 registry_not_configured` | ตรวจ `.env`, `VEHICLE_API_ENABLED` และ `VEHICLE_API_AUTH_TYPE` แล้วเริ่ม Backend ใหม่ |
| CSV ไม่มีคอลัมน์ชื่อ-สกุลหรือหน่วยงาน | เปิดไฟล์ในโฟลเดอร์ผลลัพธ์โดยตรงหลังเริ่ม Backend ใหม่ หากไฟล์เดิมยังคงอยู่ ใช้การตรวจความสอดคล้องใน Detection Logs เพื่อหาเหตุการณ์หรือค่าที่ต่างจาก SQLite |
| แผนที่หรือค้นหาสถานที่โหลดไม่ได้ | ตรวจการเข้าถึง OpenStreetMap และ Photon แยกกัน สามารถกรอกละติจูดและลองจิจูดได้เอง |
