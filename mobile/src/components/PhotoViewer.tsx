import { useCallback, useEffect, useRef, useState, type ComponentRef } from 'react'
import {
  Animated,
  FlatList,
  Modal,
  Pressable,
  ScrollView,
  StyleSheet,
  View,
  useWindowDimensions,
  type GestureResponderEvent,
  type NativeScrollEvent,
  type NativeSyntheticEvent,
} from 'react-native'
import { Text } from '@/components/Text'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { StatusBar } from 'expo-status-bar'
import { Image } from 'expo-image'
import { useVideoPlayer, VideoView } from 'expo-video'
import * as ScreenOrientation from 'expo-screen-orientation'
import type { MediaRef } from '@/api/types'
import { Icon } from '@/components/ui'
import { font } from '@/theme'

// Full-screen photo viewer, Photos-app style: swipe left/right between items,
// pinch to zoom, double-tap to zoom in/out, single tap to show/hide the chrome,
// swipe down to close (the photo follows the finger and the page behind shows
// through). The app is portrait-only except while this is open, so the viewer
// turns with the phone.
// Videos play in place (expo-video, native controls) while their page is the
// one on screen, and pause when swiped away. A video opened straight from the
// moment goes into the native full-screen player (AVPlayerViewController:
// rotates, swipe down to close), and closing that closes the viewer too.
//
// Swipe-to-close is the page's own vertical bounce: at 1× each page can bounce
// vertically (alwaysBounceVertical), the pull-down offset drives the fade, and
// letting go far or fast enough closes. Being native, it hands off cleanly to
// the horizontal pager — a scroll view only takes a drag along an axis it can
// move on.
//
// Each page is a native zoomable ScrollView (UIScrollView maximumZoomScale)
// nested inside a horizontal paging FlatList — Apple's PhotoScroller pattern,
// so a zoomed photo pans to its edge and then hands off to paging, with no
// gesture library needed. Pages are reset to 1× when they scroll off-screen.

const MAX_ZOOM = 4
const DOUBLE_TAP_MS = 250
const DOUBLE_TAP_ZOOM = 2.5
const GESTURE_GRACE_MS = 300
// Pull-down distance (pt) that closes on release, or a shorter pull that's
// flicked: iOS reports drag velocity in pt/ms, negative when pulling down.
const DISMISS_DISTANCE = 90
const DISMISS_FLICK_DISTANCE = 20
const DISMISS_FLICK_VELOCITY = -0.6

type DismissProps = {
  onDrag: (pull: number) => void
  onDismiss: () => void
}

// Scroll handlers that turn a page's pull-down bounce into swipe-to-close.
// `zoomed` says whether the page is zoomed in, when a vertical drag pans the
// photo instead. Only a finger drag (and its bounce back) counts: a rotation
// also moves the offset, and that mustn't fade the viewer.
function useDismissDrag({ onDrag, onDismiss }: DismissProps, zoomed: () => boolean) {
  const tracking = useRef(false)
  const dragging = useRef(false)
  return {
    alwaysBounceVertical: true,
    onStart: () => {
      tracking.current = true
      dragging.current = true
    },
    onPull: (e: NativeSyntheticEvent<NativeScrollEvent>) => {
      if (!tracking.current) return
      const y = e.nativeEvent.contentOffset.y
      onDrag(!zoomed() && y < 0 ? -y : 0)
      // Bounced back after letting go: the pull is over.
      if (!dragging.current && y >= -0.5) tracking.current = false
    },
    onRelease: (e: NativeSyntheticEvent<NativeScrollEvent>) => {
      dragging.current = false
      if (zoomed()) return
      const y = e.nativeEvent.contentOffset.y
      const v = e.nativeEvent.velocity?.y ?? 0
      if (y < -DISMISS_DISTANCE || (y < -DISMISS_FLICK_DISTANCE && v < DISMISS_FLICK_VELOCITY)) onDismiss()
    },
  }
}

type ZoomRef = ComponentRef<typeof ScrollView> & {
  scrollResponderZoomTo?: (rect: { x: number; y: number; width: number; height: number; animated?: boolean }) => void
}

function fullSource(m: MediaRef): { uri: string; cacheKey: string } | null {
  // Same cache key as the detail hero, so an already-loaded photo opens instantly.
  const isPhoto = (m.kind || 'photo') === 'photo'
  const uri = isPhoto ? m.url || m.thumb_url : m.thumb_url
  return uri ? { uri, cacheKey: m.key } : null
}

function ZoomPage({
  item,
  width,
  height,
  register,
  onSingleTap,
  ...dismiss
}: {
  item: MediaRef
  width: number
  height: number
  register: (ref: ZoomRef | null) => void
  onSingleTap: () => void
} & DismissProps) {
  const ref = useRef<ZoomRef | null>(null)
  const scale = useRef(1)
  const lastTap = useRef(0)
  // Last time the page zoomed or panned. A pinch's lift-off reaches the
  // Pressable as a tap, so taps right after (or during) a gesture are ignored.
  const lastGesture = useRef(0)
  const singleTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const src = fullSource(item)
  const drag = useDismissDrag(dismiss, () => scale.current > 1.01)

  const onScroll = (e: NativeSyntheticEvent<NativeScrollEvent>) => {
    const z = e.nativeEvent.zoomScale ?? 1
    if (Math.abs(z - scale.current) > 0.001) lastGesture.current = Date.now()
    scale.current = z
    drag.onPull(e)
  }
  const markGesture = () => {
    lastGesture.current = Date.now()
  }

  // Single vs double tap: hold the single tap briefly so a double tap can
  // cancel it. Double tap zooms toward the tapped point, or back out to fit.
  const onPress = (e: GestureResponderEvent) => {
    const now = Date.now()
    if (now - lastGesture.current < GESTURE_GRACE_MS) return
    if (now - lastTap.current < DOUBLE_TAP_MS) {
      lastTap.current = 0
      if (singleTimer.current) clearTimeout(singleTimer.current)
      if (scale.current > 1.01) {
        ref.current?.scrollResponderZoomTo?.({ x: 0, y: 0, width, height, animated: true })
      } else {
        const w = width / DOUBLE_TAP_ZOOM
        const h = height / DOUBLE_TAP_ZOOM
        const { locationX, locationY } = e.nativeEvent
        ref.current?.scrollResponderZoomTo?.({ x: locationX - w / 2, y: locationY - h / 2, width: w, height: h, animated: true })
      }
      return
    }
    lastTap.current = now
    singleTimer.current = setTimeout(() => {
      if (lastGesture.current < now) onSingleTap()
    }, DOUBLE_TAP_MS)
  }

  return (
    <ScrollView
      ref={(r) => {
        ref.current = r as ZoomRef | null
        register(ref.current)
      }}
      style={{ width, height }}
      contentContainerStyle={{ width, height }}
      maximumZoomScale={MAX_ZOOM}
      minimumZoomScale={1}
      bouncesZoom
      centerContent
      alwaysBounceVertical={drag.alwaysBounceVertical}
      showsHorizontalScrollIndicator={false}
      showsVerticalScrollIndicator={false}
      scrollEventThrottle={16}
      onScroll={onScroll}
      onScrollBeginDrag={() => {
        markGesture()
        drag.onStart()
      }}
      onScrollEndDrag={(e) => {
        markGesture()
        drag.onRelease(e)
      }}
    >
      <Pressable onPress={onPress} style={{ width, height }} accessibilityLabel="Photo">
        {src ? <Image source={src} style={{ width, height }} contentFit="contain" /> : null}
      </Pressable>
    </ScrollView>
  )
}

function VideoPage({
  item,
  width,
  height,
  active,
  fullscreen,
  onFullscreenExit,
  ...dismiss
}: {
  item: MediaRef
  width: number
  height: number
  active: boolean
  // Open straight into the native full-screen player.
  fullscreen: boolean
  onFullscreenExit: () => void
} & DismissProps) {
  const insets = useSafeAreaInsets()
  const view = useRef<VideoView>(null)
  const player = useVideoPlayer(item.url ?? null, (p) => {
    p.muted = false
  })
  const drag = useDismissDrag(dismiss, () => false)

  useEffect(() => {
    if (active) player.play()
    else player.pause()
  }, [active, player])

  // `fullscreen` turns on once the viewer has finished appearing — iOS won't
  // present the player over a modal that's still animating in.
  useEffect(() => {
    if (!fullscreen) return
    view.current?.enterFullscreen().catch((e) => {
      // Stay on the in-place player.
      console.warn('[viewer] enterFullscreen failed', e)
    })
  }, [fullscreen])

  // Inset below the Close button and above the home indicator, so the
  // player's own top controls (mute, fullscreen) don't sit under either.
  return (
    <ScrollView
      style={{ width, height }}
      contentContainerStyle={{
        width,
        height,
        paddingTop: insets.top + 52,
        paddingBottom: insets.bottom,
        paddingLeft: insets.left,
        paddingRight: insets.right,
      }}
      alwaysBounceVertical={drag.alwaysBounceVertical}
      showsVerticalScrollIndicator={false}
      scrollEventThrottle={16}
      onScroll={drag.onPull}
      onScrollBeginDrag={drag.onStart}
      onScrollEndDrag={drag.onRelease}
    >
      <VideoView
        ref={view}
        player={player}
        style={{ flex: 1 }}
        contentFit="contain"
        nativeControls
        allowsPictureInPicture={false}
        fullscreenOptions={{ enable: true, orientation: 'default', autoExitOnRotate: false }}
        onFullscreenExit={onFullscreenExit}
      />
    </ScrollView>
  )
}

export default function PhotoViewer({
  items,
  initialIndex,
  onClose,
}: {
  items: MediaRef[]
  initialIndex: number
  onClose: (lastIndex: number) => void
}) {
  const { width, height } = useWindowDimensions()
  const insets = useSafeAreaInsets()
  const [index, setIndex] = useState(initialIndex)
  const [chrome, setChrome] = useState(true)
  const pages = useRef(new Map<number, ZoomRef>())
  const list = useRef<FlatList<MediaRef>>(null)
  const indexRef = useRef(index)
  indexRef.current = index
  // Opened on a video: it goes straight to the native full-screen player.
  const [fullscreenKey] = useState(() => (items[initialIndex]?.kind === 'video' ? items[initialIndex].key : null))
  const [shown, setShown] = useState(false)
  // Pull-down distance while swiping to close, and the closing animation.
  const pull = useRef(new Animated.Value(0)).current
  const closing = useRef(new Animated.Value(0)).current
  const closed = useRef(false)

  // Turn with the phone while open; the rest of the app is portrait-only.
  useEffect(() => {
    void ScreenOrientation.lockAsync(ScreenOrientation.OrientationLock.DEFAULT)
    return () => {
      void ScreenOrientation.lockAsync(ScreenOrientation.OrientationLock.PORTRAIT_UP)
    }
  }, [])

  // After a rotation the pages are a new width: keep the same one on screen.
  const lastWidth = useRef(width)
  useEffect(() => {
    if (lastWidth.current === width) return
    lastWidth.current = width
    list.current?.scrollToOffset({ offset: indexRef.current * width, animated: false })
  }, [width])

  const onPageEnd = useCallback(
    (e: NativeSyntheticEvent<NativeScrollEvent>) => {
      const next = Math.round(e.nativeEvent.contentOffset.x / width)
      if (next === index) return
      // Leaving a zoomed photo: put it back to fit for when the user returns.
      pages.current.get(index)?.scrollResponderZoomTo?.({ x: 0, y: 0, width, height, animated: false })
      setIndex(next)
    },
    [index, width, height],
  )

  const close = () => onClose(index)
  // A video page's taps go to its player controls, so Close stays up there.
  const onVideo = items[index]?.kind === 'video'

  const onDrag = useCallback((y: number) => pull.setValue(y), [pull])
  // Let go after pulling down: carry on down and fade out, then close.
  const onDismiss = useCallback(() => {
    if (closed.current) return
    closed.current = true
    Animated.timing(closing, { toValue: 1, duration: 200, useNativeDriver: true }).start(() => onClose(indexRef.current))
  }, [closing, onClose])

  const backdropOpacity = Animated.multiply(
    pull.interpolate({ inputRange: [0, 320], outputRange: [1, 0], extrapolate: 'clamp' }),
    closing.interpolate({ inputRange: [0, 1], outputRange: [1, 0] }),
  )
  const contentStyle = {
    opacity: closing.interpolate({ inputRange: [0, 1], outputRange: [1, 0] }),
    transform: [{ translateY: closing.interpolate({ inputRange: [0, 1], outputRange: [0, height * 0.4] }) }],
  }
  const chromeOpacity = pull.interpolate({ inputRange: [0, 40], outputRange: [1, 0], extrapolate: 'clamp' })

  return (
    <Modal
      visible
      transparent
      animationType="fade"
      onRequestClose={close}
      onShow={() => setShown(true)}
      supportedOrientations={['portrait', 'landscape']}
    >
      <StatusBar hidden={!chrome} style="light" />
      <Animated.View style={[styles.backdrop, { opacity: backdropOpacity }]} pointerEvents="none" />
      <Animated.View style={[styles.fill, contentStyle]}>
        <FlatList
          ref={list}
          data={items}
          keyExtractor={(m) => m.key}
          horizontal
          pagingEnabled
          showsHorizontalScrollIndicator={false}
          initialScrollIndex={initialIndex}
          getItemLayout={(_, i) => ({ length: width, offset: width * i, index: i })}
          onMomentumScrollEnd={onPageEnd}
          windowSize={3}
          initialNumToRender={1}
          renderItem={({ item, index: i }) =>
            item.kind === 'video' ? (
              <VideoPage
                item={item}
                width={width}
                height={height}
                active={i === index}
                fullscreen={shown && item.key === fullscreenKey}
                onFullscreenExit={() => {
                  if (item.key === fullscreenKey) onClose(i)
                }}
                onDrag={onDrag}
                onDismiss={onDismiss}
              />
            ) : (
              <ZoomPage
                item={item}
                width={width}
                height={height}
                register={(r) => {
                  if (r) pages.current.set(i, r)
                  else pages.current.delete(i)
                }}
                onSingleTap={() => setChrome((v) => !v)}
                onDrag={onDrag}
                onDismiss={onDismiss}
              />
            )
          }
        />
        {chrome || onVideo ? (
          <Animated.View style={[StyleSheet.absoluteFill, { opacity: chromeOpacity }]} pointerEvents="box-none">
            <Pressable
              style={[styles.close, { top: insets.top + 8, left: insets.left + 16 }]}
              onPress={close}
              hitSlop={12}
              accessibilityRole="button"
              accessibilityLabel="Close"
            >
              <Icon name="xmark" size={19} color="#FFFFFF" weight="bold" />
            </Pressable>
            {items.length > 1 && !onVideo ? (
              <View style={[styles.count, { top: insets.top + 13 }]} pointerEvents="none">
                <Text style={styles.countText}>
                  {index + 1} of {items.length}
                </Text>
              </View>
            ) : null}
          </Animated.View>
        ) : null}
      </Animated.View>
    </Modal>
  )
}

const styles = StyleSheet.create({
  backdrop: { position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, backgroundColor: '#000000' },
  fill: { flex: 1 },
  close: {
    position: 'absolute',
    width: 44,
    height: 44,
    borderRadius: 22,
    backgroundColor: 'rgba(255,255,255,0.16)',
    alignItems: 'center',
    justifyContent: 'center',
  },
  count: {
    position: 'absolute',
    alignSelf: 'center',
    height: 34,
    paddingHorizontal: 14,
    borderRadius: 17,
    backgroundColor: 'rgba(255,255,255,0.16)',
    justifyContent: 'center',
  },
  countText: { color: '#FFFFFF', fontSize: 15, fontFamily: font.bold },
})
