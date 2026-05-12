import cv2
from macss import macss
import time

region = {"top": 0, "left": 0, "width": 300, "height": 600}


with macss() as sct:
    frames = 0
    start = time.time()
    while True:
        frames += 1
        frame = sct.grab(region) # Returns numpy.ndarray with RGBA Channel
        
        img = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        
        cv2.imshow("MacSS High-Speed Feed", img)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break
    print((frames/(time.time() - start)))