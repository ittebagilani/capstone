// CXRA table-side display ESP32: ST7735 1.8" TFT under the board, screens chosen by the Pi.
//
// The Pi decides WHAT to show (display/planner.py); this sketch only knows HOW to draw it.
// Drawing code is the original standalone demo's; the demo timing and encoder are gone.
//
// Link: WiFi raw TCP port 23 on hotspot `itteba`, fixed IP 172.20.10.12 (gantry .10,
// actuator .11), or USB serial 115200 — same lines on both:
//
//   SCREEN <NAME>[|field|field|field]   ->  OK            (ERR:<reason> if unknown)
//   PING                                ->  OK
//   (ESP32 -> Pi, unprompted)  BUTTON   when the push button is pressed. The Pi decides what
//                                       it means from the game state (backend/app.py).
//
//   START                 HUMAN_TURN|WHITE        SCANNING|PLAYER|Checking board...
//   HUMAN_MOVE|E2 > E4|White pawn                 THINKING|BLACK
//   CAUTION               ROBOT_MOVE|D8 > H4|Black queen
//   HAND_MOVE|F6 > D5|Black knight takes pawn     PROMOTION
//   FAULT|ROBOT FAULT|MOVE FAILED|pickup failed   SETUP|SET UP BOARD|Check a2, h7
//   GAME_END|CHECKMATE|ROBOT WINS
//
// The Pi re-sends the current screen every few seconds as a heartbeat; an identical line is
// ACKed without redrawing, so there is no flicker. After a reboot the next heartbeat restores
// the right screen.

#include <SPI.h>
#include <WiFi.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7735.h>

#if __has_include("secrets.h")
#include "secrets.h"            // WIFI_SSID / WIFI_PASS. Copy secrets.example.h. Gitignored.
#define WIFI_ENABLED 1
#else
#warning "secrets.h missing: building USB-serial only. Copy secrets.example.h to secrets.h for WiFi."
#define WIFI_ENABLED 0
#endif

#define TFT_CS 5
#define TFT_DC 2
#define TFT_RST 4
#define TFT_SCLK 18
#define TFT_MOSI 23
#define BUTTON_PIN 27          // encoder push switch, to GND (internal pull-up)

const IPAddress LOCAL_IP(172, 20, 10, 12);
const IPAddress GATEWAY(172, 20, 10, 1);
const IPAddress SUBNET(255, 255, 255, 240);
const uint16_t TCP_PORT = 23;

Adafruit_ST7735 tft(TFT_CS, TFT_DC, TFT_RST);
const uint16_t BG=0x10C3, PANEL=0x21A6, WHITE=0xFFFF, MUTED=0x9D36;
const uint16_t CYAN=0x47BD, GREEN=0x47E9, BLUE=0x64BF, AMBER=0xFDC4, RED=0xFAAA;
constexpr uint16_t rgb565(uint8_t r,uint8_t g,uint8_t b){
  return ((r & 0xF8)<<8)|((g & 0xFC)<<3)|(b>>3);
}
const uint16_t BEIGE=rgb565(244,232,211), SAND=rgb565(229,210,180);
const uint16_t ESPRESSO=rgb565(65,45,31), BROWN=rgb565(111,79,50);
const uint16_t CREAM=rgb565(255,248,232);

const int MAX_FIELDS = 4;
String f[MAX_FIELDS];          // fields after the screen name; missing ones are ""
String lastLine = "";

// ---------- drawing (from the demo sketch) ----------

// Centred text. Too wide at size 2+ -> drops a size; still too wide at size 1 -> trimmed.
void center(String s,int y,uint8_t size,uint16_t color,int maxW=156){
  int16_t x1,y1; uint16_t w,h;
  tft.setTextSize(size); tft.getTextBounds(s,0,0,&x1,&y1,&w,&h);
  while(size>1 && w>maxW){ size--; y+=4; tft.setTextSize(size); tft.getTextBounds(s,0,0,&x1,&y1,&w,&h); }
  while(s.length()>1 && w>maxW){ s.remove(s.length()-1); tft.getTextBounds(s,0,0,&x1,&y1,&w,&h); }
  tft.setTextColor(color); tft.setCursor((160-(int)w)/2-x1,y); tft.print(s);
}
void header(const String& s,uint16_t color){
  tft.fillRect(0,0,160,23,PANEL); center(s,8,1,color);
  tft.drawFastHLine(0,23,160,color);
}
void footer(const char* s,uint16_t color){
  tft.drawFastHLine(8,105,144,PANEL); center(s,113,1,color);
}
void buttonBox(const char* s,uint16_t color){
  tft.drawRoundRect(9,87,142,20,4,color); center(s,94,1,color,136);
}
void warningIcon(){
  tft.fillTriangle(80,29,62,59,98,59,AMBER);
  tft.fillRect(78,38,4,11,BG); tft.fillRect(78,52,4,4,BG);
}
String orDefault(const String& s,const char* d){ return s.length()?s:String(d); }

bool drawScreen(const String& name){
  if(name=="START"){
    tft.fillScreen(BEIGE);
    tft.drawRoundRect(8,8,144,112,7,BROWN);
    center("CXRA",27,4,ESPRESSO);
    tft.drawFastHLine(30,65,100,BROWN);
    center("AUTOMATED CHESS",73,1,BROWN);
    center("SYSTEM",84,1,BROWN);
    tft.fillRoundRect(22,99,116,16,4,ESPRESSO);
    center("PRESS TO START",103,1,CREAM);
    return true;
  }
  tft.fillScreen(BG);
  if(name=="HUMAN_TURN"){
    header("PLAYER | "+orDefault(f[0],"WHITE"),GREEN); center("YOUR TURN",37,2,GREEN);
    center("Make your move",65,1,WHITE); buttonBox("PRESS WHEN DONE",GREEN);
  } else if(name=="SCANNING"){
    bool robot=f[0]=="ROBOT"; uint16_t c=robot?BLUE:GREEN;
    header(robot?"ROBOT MOVE":"PLAYER MOVE",c); center("SCANNING",43,2,WHITE);
    center(orDefault(f[1],"Checking board..."),72,1,MUTED); footer("PLEASE WAIT",c);
  } else if(name=="HUMAN_MOVE"){
    header("PLAYER MOVE",GREEN); center(f[0],40,2,WHITE);
    center(f[1],68,1,MUTED); footer("MOVE CONFIRMED",GREEN);
  } else if(name=="THINKING"){
    header("ROBOT | "+orDefault(f[0],"BLACK"),BLUE); center("THINKING",42,2,BLUE);
    center("Calculating move...",72,1,WHITE); footer("PLEASE WAIT",MUTED);
  } else if(name=="CAUTION"){
    header("CAUTION",AMBER); warningIcon(); center("ROBOT MOVING",66,2,AMBER);
    center("Keep hands clear",89,1,WHITE); footer("DO NOT TOUCH BOARD",AMBER);
  } else if(name=="ROBOT_MOVE"){
    header("ROBOT MOVE",BLUE); center(f[0],40,2,WHITE);
    center(f[1],68,1,MUTED); footer("MOVE COMPLETE",BLUE);
  } else if(name=="HAND_MOVE"){
    header("ROBOT MOVE | BY HAND",BLUE); center(f[0],34,2,WHITE);
    center(f[1],58,1,MUTED); center("Move it for the robot",72,1,WHITE);
    buttonBox("THEN PRESS BUTTON",BLUE);
  } else if(name=="PROMOTION"){
    header("PROMOTION",AMBER); center("PROMOTE",37,2,AMBER);
    center("Place your new piece",65,1,WHITE); buttonBox("PICK IT ON HMI",AMBER);
  } else if(name=="FAULT"){
    header(orDefault(f[0],"MOVE ERROR"),RED); center(orDefault(f[1],"INVALID MOVE"),39,2,RED);
    center(orDefault(f[2],"Correct your move"),65,1,WHITE); buttonBox("FIX, THEN PRESS",RED);
  } else if(name=="SETUP"){
    header("BOARD CHECK",AMBER); center(orDefault(f[0],"SET UP BOARD"),37,2,AMBER);
    center(f[1],65,1,WHITE); buttonBox("FIX, THEN PRESS",AMBER);
  } else if(name=="GAME_END"){
    header("GAME OVER",AMBER); center(orDefault(f[0],"CHECKMATE"),34,2,AMBER);
    center(f[1],64,2,WHITE); buttonBox("PRESS: NEW GAME",CYAN);
  } else {
    return false;
  }
  return true;
}

// ---------- protocol ----------

String handle(String line){
  line.trim();
  if(line=="PING") return "OK";
  if(!line.startsWith("SCREEN ")) return "ERR:unknown_command";
  if(line==lastLine) return "OK";                 // heartbeat: already showing it
  String rest=line.substring(7);
  int bar=rest.indexOf('|');
  String name=bar<0?rest:rest.substring(0,bar);
  for(int i=0;i<MAX_FIELDS;i++) f[i]="";
  for(int i=0;bar>=0 && i<MAX_FIELDS;i++){
    int next=rest.indexOf('|',bar+1);
    f[i]=next<0?rest.substring(bar+1):rest.substring(bar+1,next);
    bar=next;
  }
  if(!drawScreen(name)){ lastLine=""; return "ERR:unknown_screen"; }
  lastLine=line;
  return "OK";
}

void pump(Stream& s,String& buf){
  while(s.available()){
    char c=s.read();
    if(c=='\r') continue;
    if(c=='\n'){ if(buf.length()) s.println(handle(buf)); buf=""; }
    else if(buf.length()<200) buf+=c;
  }
}

String serialBuf="";

// ---------- push button (debounce from the demo sketch) ----------
bool rawButton=HIGH, stableButton=HIGH;
uint32_t buttonChanged=0;
bool readPress(){
  bool raw=digitalRead(BUTTON_PIN);
  if(raw!=rawButton){rawButton=raw;buttonChanged=millis();}
  if(raw!=stableButton && millis()-buttonChanged>=35){stableButton=raw;return stableButton==LOW;}
  return false;
}

#if WIFI_ENABLED
WiFiServer server(TCP_PORT);
WiFiClient client;
String wifiBuf="";

void startWifi(){
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.config(LOCAL_IP,GATEWAY,SUBNET);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID,WIFI_PASS);
  server.begin();
  server.setNoDelay(true);
  Serial.print("WiFi: joining "); Serial.print(WIFI_SSID);
  Serial.print(" as "); Serial.print(LOCAL_IP); Serial.print(":"); Serial.println(TCP_PORT);
}

void serviceWifi(){
  static wl_status_t last=WL_IDLE_STATUS;
  static unsigned long lastTry=0;
  wl_status_t now=WiFi.status();
  if(now!=last){ Serial.print("WiFi: "); Serial.println(now==WL_CONNECTED?"connected":"disconnected"); last=now; }
  // Hotspot switched on after the ESP32: keep retrying rather than needing a power cycle.
  if(now!=WL_CONNECTED && millis()-lastTry>10000){ lastTry=millis(); WiFi.disconnect(); WiFi.begin(WIFI_SSID,WIFI_PASS); }
  WiFiClient incoming=server.accept();
  if(incoming){
    if(client && client.connected()) client.stop();   // the Pi reconnecting replaces the old link
    client=incoming; client.setNoDelay(true); wifiBuf="";
    Serial.print("WiFi: client "); Serial.println(client.remoteIP());
  }
  if(client && client.connected()) pump(client,wifiBuf);
}
#endif

void setup(){
  Serial.begin(115200);
  pinMode(BUTTON_PIN,INPUT_PULLUP);
  rawButton=stableButton=digitalRead(BUTTON_PIN);
  SPI.begin(TFT_SCLK,-1,TFT_MOSI,TFT_CS);
  tft.initR(INITR_BLACKTAB); tft.setRotation(1); tft.setTextWrap(false);
  drawScreen("START");
#if WIFI_ENABLED
  startWifi();
#endif
  Serial.println("CXRA display | SCREEN <NAME>|fields..., PING");
}

void loop(){
  pump(Serial,serialBuf);
#if WIFI_ENABLED
  serviceWifi();
#endif
  if(readPress()){
    Serial.println("BUTTON");
#if WIFI_ENABLED
    if(client && client.connected()) client.println("BUTTON");
#endif
  }
}
